"""CachyOS T3 activation tests with temporary files and mocked host commands."""

from __future__ import annotations

from contextlib import ExitStack
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch
import urllib.error

from common import cachyos_t3 as t3
from common import cachyos_aur as aur
from common import cachyos_t3_desktop as desktop
from lib.config import SetupConfig


_SQLITE_HEADER = b"SQLite format 3\x00"


class T3InstallTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.home = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.dict(os.environ, {"XDG_CACHE_HOME": "", "XDG_CONFIG_HOME": ""}))
        stack.enter_context(patch.object(t3, "is_dry_run", return_value=False))
        self.prefix = self.home / ".local/share/basaltwater/cachyos-t3"
        self.binary = self.prefix / "bin/t3"
        self.unit = self.home / ".config/systemd/user" / t3.T3_SERVICE
        self.config = SetupConfig(host="localhost", username="human", system_type="agent_cachyos",
                                  agent_tools=["codex"], web_interfaces=["t3code"])
        self.events = []
        self.active = False
        self.enabled = False
        self.failure = None
        self.launcher_layout = False
        self.desktop_version = "0.0.42-1"
        self.desktop_update = None
        stack.enter_context(patch.object(t3, "_home", return_value=self.home))
        self.user_run = stack.enter_context(patch.object(t3, "_user_run", side_effect=self.user_command))
        self.system_run = stack.enter_context(patch.object(t3, "run", side_effect=self.system_command))
        stack.enter_context(patch.object(aur, "run", self.system_run))
        stack.enter_context(patch("common.cachyos_steps.run", self.system_run))
        self.ui = stack.enter_context(patch.object(t3, "_wait_for_ui"))
        self.which = stack.enter_context(patch.object(t3.shutil, "which", side_effect=lambda name, **kw: str(Path("/usr/bin") / name)))
        # Activation/rollback cases exercise staging followed by the independent
        # worker's completion operation. Separate cases below stop at staging.
        self.stage_install = t3.install
        self.stage_desktop = t3.install_desktop

        def install_and_complete(config, stage):
            stage(config)
            if not config.dry_run:
                t3.complete_setup(self.home, "desktop" if config.t3code_desktop else "web",
                                  config._cachyos_t3_completion_request,
                                  restart_desktop=(lambda finish: None) if config.t3code_desktop else None)

        install = stack.enter_context(patch.object(t3, "install", side_effect=lambda config:
                                                  install_and_complete(config, self.stage_install)))
        install.__name__ = "install"
        install_desktop = stack.enter_context(patch.object(t3, "install_desktop", side_effect=lambda config:
                                                          install_and_complete(config, self.stage_desktop)))
        install_desktop.__name__ = "install_desktop"

    def test_web_staging_preserves_running_terminal_until_completion(self):
        target, content = self.legacy()
        self.stage_install(self.config)
        self.assertEqual(self.binary.resolve(), target)
        self.assertEqual(self.unit.read_text(), content)
        self.assertTrue(self.active)
        self.assertFalse(any("stop" in cmd or "start" in cmd for _, cmd in self.events))
        self.ui.assert_not_called()
        pending = self.prefix / "pending-completion.json"
        self.assertEqual(pending.stat().st_mode & 0o777, 0o600)
        t3.complete_setup(self.home, "web", self.config._cachyos_t3_completion_request)
        self.assertNotEqual(self.binary.resolve(), target)
        self.ui.assert_called_once()
        self.assertFalse(pending.exists())

    def test_desktop_staging_preserves_web_terminal_until_completion(self):
        self.legacy()
        config = self.desktop_config()
        self.stage_desktop(config)
        self.assertTrue(self.active)
        self.assertTrue(self.enabled)
        self.assertFalse((self.prefix / "desktop-mode").exists())
        self.assertFalse(any("stop" in cmd or "disable" in cmd for _, cmd in self.events))
        t3.complete_setup(self.home, "desktop", config._cachyos_t3_completion_request,
                          restart_desktop=lambda finish: None)
        self.assertFalse(self.active)
        self.assertFalse(self.enabled)
        self.assertIsNone(t3.collect_completion_health(self.home))

    def test_failed_desktop_relaunch_keeps_the_pending_record_for_a_retry(self):
        config = self.desktop_config()
        self.stage_desktop(config)
        request = config._cachyos_t3_completion_request
        path = self.prefix / "pending-completion.json"
        record = path.read_bytes()

        def fail_shutdown(finish):
            self.assertEqual(t3.collect_completion_health(self.home)[0], "deferred")
            raise RuntimeError("shutdown fixture failure")

        def fail_exec(finish):
            finish()
            self.assertFalse(path.exists())
            raise OSError("exec fixture failure")

        for fail, error in ((fail_shutdown, RuntimeError), (fail_exec, OSError)):
            with self.subTest(failure=fail.__name__), self.assertRaises(error):
                t3.complete_setup(self.home, "desktop", request, restart_desktop=fail)
            self.assertEqual(path.read_bytes(), record)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(t3.collect_completion_health(self.home)[0], "deferred")

        self.assertTrue(t3.complete_setup(self.home, "desktop", request, restart_desktop=lambda finish: finish()))
        self.assertIsNone(t3.collect_completion_health(self.home))

    def test_superseded_worker_cannot_activate_a_newer_unfinished_setup(self):
        target, content = self.legacy()
        self.stage_install(self.config)
        first_request = self.config._cachyos_t3_completion_request
        self.stage_install(self.config)
        self.events.clear()
        self.assertFalse(t3.complete_setup(self.home, "web", first_request))
        self.assertEqual(self.binary.resolve(), target)
        self.assertEqual(self.unit.read_text(), content)
        self.assertFalse(any("stop" in cmd or "start" in cmd for _, cmd in self.events))
        self.assertTrue((self.prefix / "pending-completion.json").exists())

    def test_unsafe_pending_record_is_preserved_without_service_changes(self):
        target, content = self.legacy()
        path = self.prefix / "pending-completion.json"
        path.symlink_to(self.home / "personal")
        with self.assertRaisesRegex(ValueError, "Unsafe T3 pending"):
            self.stage_install(self.config)
        self.assertTrue(path.is_symlink())
        self.assertEqual(self.binary.resolve(), target)
        self.assertEqual(self.unit.read_text(), content)
        self.assertTrue(self.active)

    @staticmethod
    def runtime(prefix):
        target = prefix / "lib/node_modules/t3/dist/bin.mjs"
        target.parent.mkdir(parents=True)
        target.write_text("#!/bin/sh\nexit 0\n")
        target.chmod(0o755)
        binary = prefix / "bin/t3"
        binary.parent.mkdir(parents=True)
        binary.symlink_to("../lib/node_modules/t3/dist/bin.mjs")
        return target

    def legacy(self, *, active=True, enabled=True):
        target = self.runtime(self.prefix)
        self.unit.parent.mkdir(parents=True)
        self.unit.write_text(t3._MARKER + "\n[Service]\nWorkingDirectory=/\nExecStart=" + str(self.binary) + "\n")
        self.unit.chmod(0o600)
        self.active, self.enabled = active, enabled
        return target, self.unit.read_text()

    def user_command(self, argv, home, **kwargs):
        self.events.append(("user", argv))
        if argv[:2] == ["npm", "install"]:
            if self.failure == "npm":
                raise RuntimeError("npm fixture failure")
            candidate = Path(argv[argv.index("--prefix") + 1])
            self.assertNotEqual(candidate, self.prefix)
            self.assertTrue(candidate.is_relative_to(self.prefix / "releases"))
            if self.launcher_layout:
                target = candidate / "lib/node_modules/t3/bin/t3.mjs"
                target.parent.mkdir(parents=True)
                target.write_text("#!/usr/bin/env node\n")
                target.chmod(0o755)
                (candidate / "bin").mkdir()
                (candidate / "bin/t3").symlink_to("../lib/node_modules/t3/bin/t3.mjs")
            else:
                self.runtime(candidate)
        if argv[:1] == ["env"] and argv[1].startswith("T3CODE_HOME=") and self.launcher_layout:
            candidate = Path(argv[1].split("=", 1)[1])
            if (candidate / "bin/t3").resolve() == candidate / "lib/node_modules/t3/bin/t3.mjs":
                native = candidate / "runtime/versions/0.1.1/t3"
                native.parent.mkdir(parents=True, exist_ok=True)
                native.write_text("#!/bin/sh\nexit 0\n")
                native.chmod(0o755)
        native_probe = argv[:2] == ["node", "-e"] or (
            argv[:1] == ["/usr/bin/env"] and argv[1].startswith("NODE_OPTIONS=")
        )
        if native_probe and self.failure == "native":
            raise RuntimeError("native fixture failure")
        if argv[1:2] == ["__service-preflight"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps({
                "status": "ready", "version": "0.1.14", "launcherProtocol": 4,
            }), "")
        output = "v24.22.1\n" if argv[:2] == ["node", "--version"] else (
            "t3 v0.1.1\n" if self.launcher_layout else "t3 v0.0.40\n"
        )
        return subprocess.CompletedProcess(argv, 0, output, "")

    def system_command(self, argv, **kwargs):
        self.events.append(("system", argv))
        # Model systemd's lookup independently of the installer's destination.
        config_root = Path(os.environ.get("XDG_CONFIG_HOME") or self.home / ".config")
        lookup_unit = config_root / "systemd/user" / t3.T3_SERVICE
        if argv[:3] == ["systemctl", "--user", "show"]:
            present = argv[3] == t3.T3_SERVICE and lookup_unit.exists()
            output = ("LoadState=loaded\nFragmentPath=" + str(lookup_unit) + "\n" if present else
                      "LoadState=not-found\nFragmentPath=\n")
            output += "DropInPaths=\nActiveState=" + ("active" if present and self.active else "inactive") + "\n"
            return subprocess.CompletedProcess(argv, 0, output, "")
        if argv == ["pacman", "-Qq"]:
            packages = "pacman\n" + ("t3code-bin\n" if self.desktop_version else "")
            return subprocess.CompletedProcess(argv, 0, packages, "")
        if argv[:2] == ["pacman", "-Q"]:
            return subprocess.CompletedProcess(argv, 0 if self.desktop_version else 1,
                                               f"t3code-bin {self.desktop_version}\n" if self.desktop_version else "", "")
        if argv[:2] == ["pacman", "-Qqo"]:
            package = Path(argv[-1]).name if Path(argv[-1]).name in {"shelly", "paru", "yay"} else "t3code-bin"
            return subprocess.CompletedProcess(argv, 0, package + "\n", "")
        if argv[0] in {"/usr/bin/shelly", "/usr/bin/paru", "/usr/bin/yay"}:
            if argv[1:3] == ["list-updates", "aur"] or argv[1] == "-Qua":
                if self.failure == "aur-query":
                    return subprocess.CompletedProcess(argv, 2, "", "AUR query fixture failure")
                if self.failure == "aur-json":
                    return subprocess.CompletedProcess(argv, 0, '{"unexpected": "response"}', "")
                if argv[0] == "/usr/bin/shelly":
                    records = ([{"Name": "t3code-bin", "Version": self.desktop_version,
                                 "NewVersion": self.desktop_update}] if self.desktop_update else [])
                    return subprocess.CompletedProcess(argv, 0, json.dumps(records), "")
                if not self.desktop_update:
                    return subprocess.CompletedProcess(argv, 1, "", "")
                output = "t3code-bin"
                if argv[0] == "/usr/bin/paru":
                    output += f" {self.desktop_version} -> {self.desktop_update}"
                    if self.failure == "aur-ignored":
                        output += " [ignored]"
                return subprocess.CompletedProcess(argv, 0, output + "\n", "")
            if argv[0] == "/usr/bin/shelly":
                cache = self.home / ".cache/Shelly"
                self.assertTrue(cache.is_dir(), "Cache must exist before Shelly elevates")
                self.assertEqual(cache.stat().st_uid, os.getuid())
            if self.failure == "aur":
                raise aur.CommandExecutionError(" ".join(argv), 1, "AUR fixture failure")
            if self.failure != "aur-cancel":
                self.desktop_version = self.desktop_update or "0.0.42-1"
                self.desktop_update = None
        if argv[0] == "systemd-analyze" and self.failure == "verify":
            raise RuntimeError("unit fixture failure")
        code = 0
        if "is-active" in argv:
            code = 0 if self.active else 3
        elif "is-enabled" in argv:
            code = 0 if self.enabled else 1
        elif "start" in argv:
            self.assertTrue(lookup_unit.is_file(), "systemd cannot find the unit by basename")
            self.active = True
        elif "stop" in argv:
            self.active = False
        elif "enable" in argv:
            self.assertTrue(lookup_unit.is_file(), "systemd cannot find the unit by basename")
            self.enabled = True
        elif "disable" in argv:
            self.enabled = False
            if "--now" in argv:
                self.active = False
        output = ("active\n" if self.active else "inactive\n") if "is-active" in argv else ""
        if "is-enabled" in argv:
            output = "enabled\n" if self.enabled else "disabled\n"
        return subprocess.CompletedProcess(argv, code, output, "")

    def test_node_policy_rejects_before_staging_or_stopping_previous_service(self):
        target, content = self.legacy()
        for version in ("v20.20.2", "v22.23.4", "v23.11.0", "v24.22.0", "v25.0.0", "v26.12.0", "v27.0.0"):
            with self.subTest(version=version), patch.object(t3, "_user_run", return_value=
                    subprocess.CompletedProcess([], 0, version, "")) as run:
                with self.assertRaisesRegex(RuntimeError, "requires managed Node"):
                    t3.install(self.config)
                run.assert_called_once()
                self.assertEqual(self.binary.resolve(), target)
                self.assertEqual(self.unit.read_text(), content)
                self.assertTrue(self.active)
                self.assertFalse((self.prefix / "releases").exists())

    def test_current_node_floor_is_accepted_before_staging(self):
        original = self.user_command

        def command(argv, home, **kwargs):
            if argv == ["node", "--version"]:
                return subprocess.CompletedProcess(argv, 0, "v26.12.1\n", "")
            return original(argv, home, **kwargs)

        self.user_run.side_effect = command
        t3.install(self.config)
        self.assertTrue(self.binary.exists())
        self.ui.assert_called_once()

    def test_initial_install_validates_before_activation_and_keeps_cli_path(self):
        t3.install(self.config)
        self.assertTrue(self.binary.resolve().is_relative_to(self.prefix / "releases"))
        content = self.unit.read_text()
        self.assertIn("UMask=0077", content)
        for directive in ("CPUWeight=1000", "IOWeight=1000", "MemoryLow=1536M",
                          "OOMScoreAdjust=100", "ManagedOOMPreference=avoid",
                          "OOMPolicy=continue", "SuccessExitStatus=130", "Restart=on-failure"):
            self.assertIn("\n" + directive + "\n", content)
        self.assertIn("WorkingDirectory=" + str(self.home / "repos"), content)
        self.assertNotIn('WorkingDirectory="', content)
        self.assertIn("--host 127.0.0.1 --port 3773", content)
        self.assertIn('--base-dir "' + str(self.prefix / "data") + '"', content)
        self.assertIn("UnsetEnvironment=T3CODE_STATE_DIR", content)
        self.ui.assert_called_once_with("http://127.0.0.1:3773/")
        verify = next(i for i, (_, cmd) in enumerate(self.events) if cmd[0] == "systemd-analyze")
        start = next(i for i, (_, cmd) in enumerate(self.events) if "start" in cmd)
        native = next(i for i, (_, cmd) in enumerate(self.events) if cmd[:2] == ["node", "-e"])
        self.assertLess(native, verify)
        self.assertLess(verify, start)
        self.assertFalse((self.prefix / ".activation").exists())

    def test_custom_config_root_activates_updates_and_switches_to_desktop(self):
        default_unit = self.unit
        root = self.home / "custom config"
        self.unit = root / "systemd/user" / t3.T3_SERVICE
        with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(root)}):
            t3.preflight(self.config)
            self.assertFalse(root.exists())
            t3.install(self.config)
            first = self.binary.resolve()
            self.assertTrue(self.unit.is_file())
            self.assertTrue(self.active)
            self.assertTrue(self.enabled)
            self.assertFalse(default_unit.exists())
            t3.install(self.config)
            self.assertNotEqual(self.binary.resolve(), first)
            t3.install_desktop(self.desktop_config())
            self.assertFalse(self.active)
            self.assertFalse(self.enabled)
            self.assertTrue((root / "autostart" / desktop.AUTOSTART_NAME).is_file())
        self.assertFalse(default_unit.exists())

    def test_custom_config_root_rolls_back_the_same_unit(self):
        root = self.home / "custom"
        self.unit = root / "systemd/user" / t3.T3_SERVICE
        with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(root)}):
            t3.install(self.config)
            target = self.binary.resolve()
            content = self.unit.read_text()
            self.ui.side_effect = RuntimeError("UI fixture failure")
            with self.assertRaisesRegex(RuntimeError, "UI fixture failure"):
                t3.install(self.config)
        self.assertEqual(self.unit.read_text(), content)
        self.assertEqual(self.binary.resolve(), target)
        self.assertTrue(self.active)
        self.assertTrue(self.enabled)
        self.assertFalse((self.home / ".config").exists())

    def assert_path_rejected_before_commands(self, error, message):
        for operation, config in ((t3.preflight, self.config), (t3.install, self.config),
                                  (t3.install_desktop, self.desktop_config())):
            with self.subTest(operation=operation.__name__), self.assertRaisesRegex(error, message):
                operation(config)
        self.system_run.assert_not_called()
        self.user_run.assert_not_called()

    def test_relative_traversal_and_control_character_config_roots_are_rejected(self):
        for configured in ("relative", "../relative", str(self.home / "child/../config"),
                           str(self.home / "bad\nconfig")):
            with self.subTest(configured=configured), \
                    patch.dict(os.environ, {"XDG_CONFIG_HOME": configured}):
                self.assert_path_rejected_before_commands(ValueError, "path|Path")
        self.assertEqual(list(self.home.iterdir()), [])

    def test_unit_path_rejects_symlinked_directories_and_unit_files(self):
        outside = self.home / "outside"
        outside.mkdir()
        root = self.home / "custom"
        for relative in (".", "systemd", "systemd/user", "systemd/user/" + t3.T3_SERVICE):
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.symlink_to(outside)
            with self.subTest(relative=relative), patch.dict(os.environ, {"XDG_CONFIG_HOME": str(root)}):
                self.assert_path_rejected_before_commands(ValueError, "Unsafe T3 user-unit")
            self.assertTrue(path.is_symlink())
            path.unlink()
        self.assertEqual(list(outside.iterdir()), [])

    def test_unit_path_rejects_foreign_owned_config_directories_and_unit(self):
        root = self.home / "custom"
        unit = root / "systemd/user" / t3.T3_SERVICE
        unit.parent.mkdir(parents=True)
        unit.write_text(t3._MARKER + "\n")
        original_lstat = Path.lstat
        for foreign in (root, root / "systemd", unit.parent, unit):
            def lstat(path, *args, **kwargs):
                info = original_lstat(path, *args, **kwargs)
                if path == foreign:
                    fields = list(info)
                    fields[4] = os.getuid() + 1
                    return os.stat_result(fields)
                return info
            with self.subTest(foreign=foreign), patch.dict(os.environ, {"XDG_CONFIG_HOME": str(root)}), \
                    patch.object(Path, "lstat", lstat):
                self.assert_path_rejected_before_commands(ValueError, "ownership")
        self.assertEqual(unit.read_text(), t3._MARKER + "\n")

    def test_unit_path_rejects_wrong_file_types(self):
        root = self.home / "custom"
        for relative in (".", "systemd", "systemd/user"):
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("personal file\n")
            with self.subTest(relative=relative), patch.dict(os.environ, {"XDG_CONFIG_HOME": str(root)}):
                self.assert_path_rejected_before_commands(ValueError, "Unsafe T3 user-unit directory")
            self.assertEqual(path.read_text(), "personal file\n")
            path.unlink()
        unit = root / "systemd/user" / t3.T3_SERVICE
        unit.mkdir(parents=True)
        with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(root)}):
            self.assert_path_rejected_before_commands(ValueError, "Unsafe T3 user-unit file")
        self.assertTrue(unit.is_dir())

    def test_changed_config_root_refuses_old_default_units_without_stopping_them(self):
        _target, content = self.legacy()
        root = self.home / "custom"
        for name in (t3.T3_SERVICE, "t3code.service"):
            previous = self.unit.with_name(name)
            self.unit.rename(previous)
            with self.subTest(name=name), patch.dict(os.environ, {"XDG_CONFIG_HOME": str(root)}):
                self.assert_path_rejected_before_commands(RuntimeError, "original configuration")
            self.assertEqual(previous.read_text(), content)
            previous.rename(self.unit)
        self.assertTrue(self.active)
        self.assertTrue(self.enabled)
        self.assertFalse(root.exists())

    def test_custom_root_does_not_adopt_an_effective_unit_from_another_root(self):
        root = self.home / "custom"
        original = self.system_command
        def command(argv, **kwargs):
            if argv[:4] == ["systemctl", "--user", "show", t3.T3_SERVICE]:
                return subprocess.CompletedProcess(argv, 0,
                    "LoadState=loaded\nFragmentPath=/other/config/systemd/user/" + t3.T3_SERVICE +
                    "\nDropInPaths=\nActiveState=active\n", "")
            return original(argv, **kwargs)
        self.system_run.side_effect = command
        with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(root)}):
            for operation, config in ((t3.install, self.config), (t3.install_desktop, self.desktop_config())):
                with self.assertRaisesRegex(RuntimeError, "overridden"):
                    operation(config)
        self.user_run.assert_not_called()
        self.assertTrue(all(call.args[0][:3] == ["systemctl", "--user", "show"]
                            for call in self.system_run.call_args_list))
        self.assertFalse(root.exists())

    def test_reruns_preserve_previous_release_and_prune_only_older_managed_ones(self):
        target, _ = self.legacy()
        t3.install(self.config)
        first = self.binary.resolve()
        unrelated = self.prefix / "releases/personal"
        unrelated.mkdir()
        (unrelated / "keep.txt").write_text("keep")
        t3.install(self.config)
        second = self.binary.resolve()
        self.assertNotEqual(first, second)
        self.assertTrue(first.exists())
        t3.install(self.config)
        self.assertFalse(first.exists())
        self.assertTrue(second.exists())
        self.assertTrue(target.exists())  # Legacy npm data is never pruned.
        self.assertTrue((unrelated / "keep.txt").exists())

    def test_launcher_download_stays_in_candidate_and_survives_activation_rename(self):
        self.launcher_layout = True
        desktop_runtime = self.home / ".t3/runtime/versions/0.1.1/t3"
        desktop_runtime.parent.mkdir(parents=True)
        desktop_runtime.write_text("desktop runtime retained")
        for _ in range(2):
            self.events.clear()
            t3.install(self.config)
            native = self.binary.resolve()
            self.assertTrue(native.is_relative_to(self.prefix / "releases"))
            self.assertEqual(native.relative_to(native.parents[3]), Path("runtime/versions/0.1.1/t3"))
            self.assertFalse(os.path.isabs(os.readlink(native.parents[3] / "bin/t3")))
            self.assertIn(str(native.parents[3] / "bin/t3"), self.unit.read_text())
            self.assertEqual(desktop_runtime.read_text(), "desktop runtime retained")
            version_calls = [cmd for _, cmd in self.events if cmd[:1] == ["env"]]
            self.assertEqual(len(version_calls), 2)
            for cmd in version_calls:
                self.assertEqual(cmd[1], "T3CODE_HOME=" + str(Path(cmd[2]).parent.parent))
            probes = [i for i, (_, cmd) in enumerate(self.events) if cmd[:1] == ["/usr/bin/env"]]
            verify = next(i for i, (_, cmd) in enumerate(self.events) if cmd[0] == "systemd-analyze")
            self.assertEqual(len(probes), 2)
            self.assertTrue(all(i < verify for i in probes))
            self.assertFalse(any(cmd[:2] == ["node", "-e"] for _, cmd in self.events))

    def test_launcher_native_failure_keeps_previous_service_and_desktop_runtime(self):
        target, content = self.legacy()
        self.launcher_layout = True
        self.failure = "native"
        with self.assertRaisesRegex(RuntimeError, "native fixture failure"):
            t3.install(self.config)
        self.assertEqual(self.binary.resolve(), target)
        self.assertEqual(self.unit.read_text(), content)
        self.assertTrue(self.active)
        self.assertFalse(any("stop" in cmd for _, cmd in self.events))
        self.assertEqual(list((self.prefix / "releases").iterdir()), [])
        self.assertFalse((self.home / ".t3").exists())

    def test_launcher_rejects_missing_or_external_download_without_repointing_cli(self):
        launcher = self.prefix / "lib/node_modules/t3/bin/t3.mjs"
        launcher.parent.mkdir(parents=True)
        launcher.write_text("#!/usr/bin/env node\n")
        self.binary.parent.mkdir(parents=True)
        self.binary.symlink_to("../lib/node_modules/t3/bin/t3.mjs")
        native = self.prefix / "runtime/versions/0.1.1/t3"
        native.parent.mkdir(parents=True)
        outside = self.home / "personal-t3"
        outside.write_text("retained")
        for external in (False, True):
            with self.subTest(external=external):
                if external:
                    native.symlink_to(outside)
                with patch.object(t3, "_user_run", return_value=subprocess.CompletedProcess(
                    [], 0, "t3 v0.1.1\n", ""
                )) as command, self.assertRaisesRegex(ValueError, "unsafe T3 runtime"):
                    t3._check_runtime(self.prefix, self.home)
                command.assert_called_once()
                self.assertEqual(self.binary.resolve(), launcher)
                self.assertEqual(outside.read_text(), "retained")

    def test_staging_failures_never_change_or_stop_the_old_service(self):
        target, content = self.legacy()
        for failure in ("npm", "native", "verify"):
            with self.subTest(failure=failure):
                self.failure = failure
                self.events.clear()
                with self.assertRaises(RuntimeError):
                    t3.install(self.config)
                self.assertEqual(self.binary.resolve(), target)
                self.assertEqual(self.unit.read_text(), content)
                self.assertTrue(self.active)
                self.assertFalse(any("stop" in cmd for _, cmd in self.events))
                self.assertEqual(list((self.prefix / "releases").iterdir()), [])

    def test_web_update_refuses_legacy_data_at_preflight_and_activation(self):
        t3.install(self.config)
        self.stage_install(self.config)
        target = self.binary.resolve()
        content = self.unit.read_bytes()
        pending = self.prefix / "pending-completion.json"
        record = pending.read_bytes()
        legacy = self.prefix / "data/userdata/state.sqlite"
        legacy.parent.mkdir()
        legacy.write_bytes(b"legacy history")
        self.events.clear()

        for action in (t3.preflight, self.stage_install):
            with self.assertRaisesRegex(RuntimeError, r"Orchestrator V1.*v2\.0\.0-rc\.7"):
                action(self.config)
        self.assertEqual(self.events, [])
        with self.assertRaisesRegex(RuntimeError, "Orchestrator V1"):
            t3.complete_setup(self.home, "web", self.config._cachyos_t3_completion_request)

        self.assertEqual(self.binary.resolve(), target)
        self.assertEqual(self.unit.read_bytes(), content)
        self.assertEqual(pending.read_bytes(), record)
        self.assertEqual(legacy.read_bytes(), b"legacy history")
        self.assertTrue(self.active)
        self.assertTrue(self.enabled)
        self.assertFalse(any("start" in cmd or "stop" in cmd for _, cmd in self.events))

    def test_web_database_preflight_can_reject_staging_or_completion_without_stopping_service(self):
        t3.install(self.config)
        target = self.binary.resolve()
        content = self.unit.read_text()
        database = self.prefix / "data/userdata/statev2.sqlite"
        database.parent.mkdir()
        database.write_bytes(_SQLITE_HEADER + b"migration history")
        response = {"status": "blocked", "version": "0.1.14", "reason": "private fixture"}

        def command(argv, home, **kwargs):
            if argv[1:2] != ["__service-preflight"]:
                return self.user_command(argv, home, **kwargs)
            self.events.append(("user", argv))
            self.assertEqual(argv[2:], ["--database-path", str(database), "--launcher-protocol", "4"])
            self.assertTrue(Path(argv[0]).is_relative_to(self.prefix / "releases"))
            self.assertTrue(kwargs["capture_output"])
            return subprocess.CompletedProcess(argv, 0, json.dumps(response), "")

        self.user_run.side_effect = command
        self.ui.reset_mock()
        self.events.clear()
        with self.assertRaisesRegex(RuntimeError, "^T3 preflight refused the existing web database"):
            self.stage_install(self.config)
        self.assertFalse((self.prefix / "pending-completion.json").exists())

        response = {"status": "ready", "version": "0.1.14", "launcherProtocol": 4}
        self.stage_install(self.config)
        response["launcherProtocol"] = 3
        with self.assertRaisesRegex(RuntimeError, "could not confirm compatibility"):
            t3.complete_setup(self.home, "web", self.config._cachyos_t3_completion_request)

        self.assertEqual(self.binary.resolve(), target)
        self.assertEqual(self.unit.read_text(), content)
        self.assertTrue(self.active)
        self.assertTrue(self.enabled)
        self.assertTrue((self.prefix / "pending-completion.json").exists())
        self.assertEqual(database.read_bytes(), _SQLITE_HEADER + b"migration history")
        self.assertFalse(any("stop" in cmd for _, cmd in self.events))
        self.ui.assert_not_called()

    def test_web_rollback_checks_previous_runtime_against_database_after_candidate_stops(self):
        t3.install(self.config)
        previous_cli = Path(os.path.normpath(self.binary.parent / os.readlink(self.binary)))
        content = self.unit.read_text()
        database = self.prefix / "data/userdata/statev2.sqlite"
        database.parent.mkdir()
        database.write_bytes(_SQLITE_HEADER + b"119")

        def command(argv, home, **kwargs):
            if argv[1:2] != ["__service-preflight"]:
                return self.user_command(argv, home, **kwargs)
            self.events.append(("user", argv))
            old = Path(argv[0]) == previous_cli
            response = {"status": "ready", "version": "0.1.13" if old else "0.1.14", "launcherProtocol": 4}
            if old:
                self.assertFalse(self.active, "Candidate must stop before checking the previous runtime")
                if database.read_bytes() == _SQLITE_HEADER + b"130":
                    response = {"status": "blocked", "version": "0.1.13", "reason": "private fixture"}
            return subprocess.CompletedProcess(argv, 0, json.dumps(response), "")

        self.user_run.side_effect = command
        for migrated in (False, True):
            def fail_startup(_url):
                if migrated:
                    database.write_bytes(_SQLITE_HEADER + b"130")
                raise RuntimeError("startup failure")

            self.ui.side_effect = fail_startup
            self.events.clear()
            with self.subTest(migrated=migrated), patch("sys.stdout", new_callable=io.StringIO) as output:
                with self.assertRaisesRegex(RuntimeError, "startup failure"):
                    t3.install(self.config)
                self.assertNotIn("private fixture", output.getvalue())
                self.assertEqual(self.active, not migrated)
                self.assertEqual(self.enabled, not migrated)
                self.assertEqual(sum("start" in cmd for _, cmd in self.events), 1 if migrated else 2)
                self.assertEqual(self.binary.resolve(), previous_cli.resolve())
                self.assertEqual(self.unit.read_text(), content)
                self.assertFalse((self.prefix / ".activation").exists())
                pending = t3._pending_completion(self.prefix)
                self.assertTrue(Path(pending["candidate"]).exists())
                if migrated:
                    self.assertIn("with the service disabled", output.getvalue())
                    self.assertEqual(database.read_bytes(), _SQLITE_HEADER + b"130")

        self.ui.side_effect = None
        self.assertTrue(t3.complete_setup(self.home, "web", self.config._cachyos_t3_completion_request))
        self.assertTrue(self.active)
        self.assertTrue(self.enabled)
        self.assertEqual(database.read_bytes(), _SQLITE_HEADER + b"130")
        self.assertFalse((self.prefix / "pending-completion.json").exists())

    def test_rollback_leaves_a_web_unit_with_a_different_data_directory_disabled(self):
        t3.install(self.config)
        old_binary = self.binary.resolve()
        original = self.unit.read_text()
        content = original.replace(t3._unit_exec_arg(str(self.prefix / "data")),
                                   t3._unit_exec_arg(str(self.home / "other data")))
        self.assertNotEqual(content, original)
        self.unit.write_text(content)
        self.ui.side_effect = RuntimeError("UI fixture failure")
        self.events.clear()

        with self.assertRaisesRegex(RuntimeError, "UI fixture failure"):
            t3.install(self.config)

        self.assertEqual(self.unit.read_text(), content)
        self.assertEqual(self.binary.resolve(), old_binary)
        self.assertFalse(self.active)
        self.assertFalse(self.enabled)
        self.assertEqual(sum("start" in cmd for _, cmd in self.events), 1)

    def test_startup_failure_restores_legacy_web_unit_without_reopening_shared_data(self):
        target, content = self.legacy()
        legacy = self.home / ".t3/userdata/state.sqlite"
        legacy.parent.mkdir(parents=True)
        legacy.write_bytes(b"retained shared data")
        self.ui.side_effect = RuntimeError("UI fixture failure")
        with patch("sys.stdout", new_callable=io.StringIO) as output:
            with self.assertRaisesRegex(RuntimeError, "UI fixture failure"):
                t3.install(self.config)
        self.assertIn("predates isolated data", output.getvalue())
        self.assertIn("v2.0.0-rc.7", output.getvalue())
        self.assertEqual(self.binary.resolve(), target)
        self.assertEqual(self.unit.read_text(), content)
        self.assertEqual(self.unit.stat().st_mode & 0o777, 0o600)
        self.assertFalse(self.active)
        self.assertFalse(self.enabled)
        self.assertEqual(sum("start" in cmd for _, cmd in self.events), 1)
        self.assertEqual(legacy.read_bytes(), b"retained shared data")
        self.assertFalse((self.prefix / ".activation").exists())

    def test_failed_initial_install_removes_new_unit_and_does_not_leave_service_enabled(self):
        self.ui.side_effect = RuntimeError("UI fixture failure")
        with self.assertRaises(RuntimeError):
            t3.install(self.config)
        self.assertFalse(self.unit.exists())
        self.assertFalse(self.binary.exists())
        self.assertFalse(self.binary.is_symlink())
        self.assertFalse(self.active)
        self.assertFalse(self.enabled)

    def test_rollback_preserves_previously_disabled_inactive_service(self):
        self.legacy(active=False, enabled=False)
        self.ui.side_effect = RuntimeError("UI fixture failure")
        with self.assertRaises(RuntimeError):
            t3.install(self.config)
        self.assertFalse(self.active)
        self.assertFalse(self.enabled)

    def test_keyboard_interrupt_rolls_back_before_propagating(self):
        target, content = self.legacy()
        self.ui.side_effect = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            t3.install(self.config)
        self.assertEqual(self.binary.resolve(), target)
        self.assertEqual(self.unit.read_text(), content)

    def test_interrupted_recovery_keeps_snapshots_and_retries_on_next_setup(self):
        target, content = self.legacy()
        self.ui.side_effect = RuntimeError("UI fixture failure")
        actual_recover = t3._recover_activation
        def recover(prefix, unit, **kwargs):
            if (prefix / ".activation").exists():
                raise RuntimeError("recovery fixture failure")
            return actual_recover(prefix, unit, **kwargs)
        with patch.object(t3, "_recover_activation", side_effect=recover), \
                self.assertRaisesRegex(RuntimeError, "recovery is incomplete"):
            t3.install(self.config)
        self.assertTrue((self.prefix / ".activation/state.json").exists())
        self.assertTrue(self.binary.resolve().exists())
        self.assertTrue(target.exists())
        self.failure = "npm"
        with self.assertRaisesRegex(RuntimeError, "npm fixture failure"):
            t3.install(self.config)
        # Recovery can stop the owning terminal, so even interrupted recovery
        # waits for a successfully staged setup's independent completion worker.
        self.assertTrue((self.prefix / ".activation").exists())
        self.failure = None
        self.ui.side_effect = None
        t3.install(self.config)
        self.assertTrue(target.exists())
        self.assertTrue(self.active)
        self.assertFalse((self.prefix / ".activation").exists())

    def interrupt_first_rollback_reload(self):
        self.failure = "rollback-reload"
        self.ui.side_effect = RuntimeError("UI fixture failure")
        cached = False

        def command(argv, **kwargs):
            nonlocal cached
            if argv[:4] == ["systemctl", "--user", "show", t3.T3_SERVICE] and cached and not self.unit.exists():
                self.events.append(("system", argv))
                return subprocess.CompletedProcess(argv, 0,
                    f"LoadState=loaded\nFragmentPath={self.unit}\nDropInPaths=\nActiveState=inactive\n", "")
            if argv == ["systemctl", "--user", "daemon-reload"]:
                if not self.unit.exists() and self.failure == "rollback-reload":
                    raise RuntimeError("rollback reload fixture failure")
                cached = self.unit.exists()
            return self.system_command(argv, **kwargs)

        self.system_run.side_effect = command
        with self.assertRaisesRegex(RuntimeError, "recovery is incomplete"):
            t3.install(self.config)
        self.assertFalse(self.unit.exists())
        self.assertFalse(self.binary.is_symlink())
        self.assertTrue((self.prefix / ".activation/state.json").exists())
        self.failure = None
        self.ui.side_effect = None
        self.events.clear()

    def test_initial_rollback_reload_failure_allows_readonly_preflight_and_retry(self):
        self.interrupt_first_rollback_reload()
        transaction = self.prefix / ".activation"
        # Reading may update atime; file identity, permissions and writes must
        # remain unchanged during preflight.
        def snapshots():
            return {path.name: (info.st_ino, info.st_mode, info.st_mtime_ns, info.st_ctime_ns)
                    for path in transaction.iterdir() for info in (path.lstat(),)}
        before = snapshots()
        t3.preflight(self.config)
        self.assertEqual(before, snapshots())
        self.assertTrue(all(cmd[:3] == ["systemctl", "--user", "show"] for _, cmd in self.events))
        t3.install(self.config)
        self.assertFalse(transaction.exists())
        self.assertTrue(self.binary.resolve().is_file())
        self.assertTrue(self.active)
        self.assertTrue(self.enabled)

    def test_desktop_can_finish_initial_web_rollback_with_cached_unit(self):
        self.interrupt_first_rollback_reload()
        self.config.t3code_desktop = True
        self.config.web_interfaces = []
        t3.preflight(self.config)
        t3.install_desktop(self.config)
        self.assertFalse((self.prefix / ".activation").exists())
        self.assertFalse(self.unit.exists())
        self.assertFalse(self.active)
        self.assertFalse(self.enabled)
        self.assertTrue(desktop.autostart_path(self.home).is_file())

    def test_cached_missing_unit_requires_owned_fresh_inactive_recovery(self):
        self.interrupt_first_rollback_reload()
        command = self.system_run.side_effect
        fields = dict(LoadState="loaded", FragmentPath=str(self.unit), DropInPaths="", ActiveState="inactive")
        for overrides in ({"FragmentPath": "/etc/systemd/user/foreign.service"},
                          {"DropInPaths": "/etc/systemd/user/service.d/custom.conf"},
                          {"ActiveState": "active"}, {"ActiveState": "activating"}):
            def show(argv, **kwargs):
                if argv[:4] == ["systemctl", "--user", "show", t3.T3_SERVICE]:
                    output = "".join(f"{key}={value}\n" for key, value in (fields | overrides).items())
                    return subprocess.CompletedProcess(argv, 0, output, "")
                return command(argv, **kwargs)
            self.system_run.side_effect = show
            with self.subTest(overrides=overrides), self.assertRaisesRegex(RuntimeError, "Unmanaged"):
                t3.preflight(self.config)
        self.system_run.side_effect = command
        record = self.prefix / ".activation/state.json"
        original = record.read_text()
        for key in ("had_unit", "was_active", "was_enabled"):
            record.write_text(json.dumps(json.loads(original) | {key: True}))
            with self.subTest(key=key), self.assertRaisesRegex(RuntimeError, "Unmanaged"):
                t3.preflight(self.config)
        record.write_text("{}")
        with self.assertRaisesRegex(ValueError, "Invalid T3 recovery record"):
            t3.preflight(self.config)
        record.write_text(original)
        (record.parent / "owner").write_text("foreign")
        with self.assertRaisesRegex(ValueError, "Unmanaged T3 .activation"):
            t3.preflight(self.config)
        shutil.rmtree(record.parent)
        with self.assertRaisesRegex(RuntimeError, "Unmanaged"):
            t3.preflight(self.config)
        self.assertFalse(any("stop" in cmd or "start" in cmd for _, cmd in self.events))

    def test_outside_binary_link_and_unmanaged_unit_are_preserved(self):
        self.binary.parent.mkdir(parents=True)
        outside = self.home / "personal-t3"
        outside.write_text("keep")
        self.binary.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "unsafe T3 runtime"):
            t3.install(self.config)
        self.assertEqual(outside.read_text(), "keep")
        self.unit.write_text("# personal service\n")
        with self.assertRaisesRegex(ValueError, "unmanaged"):
            t3.install(self.config)
        self.assertEqual(self.unit.read_text(), "# personal service\n")

    def test_upstream_service_is_refused_without_stopping_it(self):
        upstream = self.unit.with_name("t3code.service")
        upstream.parent.mkdir(parents=True)
        upstream.write_text("# upstream\n")
        with self.assertRaisesRegex(RuntimeError, "original installer"):
            t3.install(self.config)
        self.system_run.assert_not_called()

    def test_failed_recovery_retains_runtime_if_stop_fails(self):
        self.legacy()
        self.ui.side_effect = RuntimeError("UI fixture failure")
        stop_calls = 0
        def command(argv, **kwargs):
            nonlocal stop_calls
            if "stop" in argv:
                stop_calls += 1
                if stop_calls == 2:
                    return subprocess.CompletedProcess(argv, 1, "", "")
            return self.system_command(argv, **kwargs)
        self.system_run.side_effect = command
        with self.assertRaisesRegex(RuntimeError, "recovery is incomplete"):
            t3.install(self.config)
        self.assertTrue(self.binary.resolve().exists())
        self.assertTrue((self.prefix / ".activation/state.json").exists())

    def test_recovery_preserves_external_unit_edits(self):
        self.legacy()
        def fail_and_edit(url):
            self.unit.write_text(t3._MARKER + "\n# human change\n")
            raise RuntimeError("UI fixture failure")
        self.ui.side_effect = fail_and_edit
        with self.assertRaisesRegex(RuntimeError, "recovery is incomplete"):
            t3.install(self.config)
        self.assertIn("human change", self.unit.read_text())
        self.assertTrue(self.binary.resolve().exists())

    def test_recovery_rejects_removed_runtime_or_unit(self):
        for removed in ("unit", "binary"):
            with self.subTest(removed=removed):
                shutil.rmtree(self.prefix, ignore_errors=True)
                shutil.rmtree(self.home / ".config", ignore_errors=True)
                self.unit.unlink(missing_ok=True)
                self.legacy()
                self.ui.side_effect = RuntimeError("UI fixture failure")

                def fail_and_remove(_url):
                    if removed == "unit":
                        self.unit.unlink()
                    else:
                        self.binary.unlink()
                    raise RuntimeError("UI fixture failure")

                self.ui.side_effect = fail_and_remove
                with self.assertRaisesRegex(RuntimeError, "recovery is incomplete"):
                    t3.install(self.config)
                self.assertTrue((self.prefix / ".activation/state.json").exists())

    def test_unmanaged_recovery_directory_is_preserved(self):
        transaction = self.prefix / ".activation"
        transaction.mkdir(parents=True)
        (transaction / "personal.txt").write_text("keep")
        with self.assertRaisesRegex(ValueError, "Unmanaged T3 .activation"):
            t3.install(self.config)
        self.assertEqual((transaction / "personal.txt").read_text(), "keep")

    def test_runtime_version_and_native_failure_prevent_activation(self):
        self.prefix.mkdir(parents=True)
        self.runtime(self.prefix)
        with patch.object(t3, "_user_run", return_value=subprocess.CompletedProcess([], 0, "../bad\n", "")), \
                self.assertRaisesRegex(RuntimeError, "valid version"):
            t3._check_runtime(self.prefix, self.home)

    def test_private_lan_url_and_unicode_paths(self):
        self.config.web_interface_host = "192.168.1.50"
        self.config.agent_workspace = str(self.home / "é work%")
        t3.install(self.config)
        self.assertIn("--host 192.168.1.50", self.unit.read_text())
        self.assertIn("WorkingDirectory=" + str(self.home / "é work%%") + "/\n", self.unit.read_text())
        self.ui.assert_called_once_with("http://192.168.1.50:3773/")
        self.assertEqual(t3._unit_quote("PATH=/home/é/%"), '"PATH=/home/é/%%"')

    def test_workspace_unit_keeps_literal_quotes_backslashes_and_trailing_spaces(self):
        self.config.agent_workspace = str(self.home / 'workspace "quoted" %n\\ ')
        t3.install(self.config)
        self.assertIn('WorkingDirectory=' + str(self.home) + '/workspace "quoted" %%n\\ /\n', self.unit.read_text())
        self.assertTrue(Path(self.config.agent_workspace).is_dir())
        self.ui.assert_called_once()

    def test_setup_lock_refuses_concurrent_install(self):
        self.prefix.mkdir(parents=True)
        with t3._setup_lock(self.prefix), self.assertRaisesRegex(RuntimeError, "Another CachyOS T3"):
            t3.install(self.config)
        self.assertFalse(any(cmd[:2] == ["npm", "install"] for _, cmd in self.events))

    def desktop_config(self):
        return SetupConfig(host="localhost", username="human", system_type="agent_cachyos",
                           agent_tools=["codex"], t3code_desktop=True)

    def test_current_desktop_is_checked_without_reinstalling_or_launching(self):
        t3.install_desktop(self.desktop_config())
        self.assertEqual(desktop.autostart_path(self.home).read_text(), desktop.AUTOSTART_ENTRY)
        self.assertTrue((self.prefix / "desktop-mode").is_file())
        self.assertFalse(self.unit.exists())
        self.assertFalse(self.binary.exists())
        helpers = [cmd for _, cmd in self.events
                   if cmd[0] in {"/usr/bin/shelly", "/usr/bin/paru", "/usr/bin/yay"}]
        self.assertEqual(helpers, [["/usr/bin/shelly", "list-updates", "aur", "--json"]])
        self.assertFalse(any(cmd[0] in {"npm", "/usr/bin/t3code"} for _, cmd in self.events))
        self.assertFalse((self.home / ".cache").exists())

    def test_broken_desktop_package_cannot_stage_a_mode_switch(self):
        self.legacy()
        for path in ("/usr/bin/t3code", "/opt/t3code-bin/AppRun", "/opt/t3code-bin/t3code"):
            for fault in ("missing", "wrong owner"):
                with self.subTest(path=path, fault=fault):
                    def which(name, **kwargs):
                        return None if name == path and fault == "missing" else str(Path("/usr/bin") / name)

                    def run(argv, **kwargs):
                        if argv == ["pacman", "-Qqo", "--", path] and fault == "wrong owner":
                            return subprocess.CompletedProcess(argv, 0, "another-package\n", "")
                        return self.system_command(argv, **kwargs)

                    self.which.side_effect = which
                    self.system_run.side_effect = run
                    with self.assertRaisesRegex(RuntimeError, path):
                        self.stage_desktop(self.desktop_config())
                    self.assertFalse(desktop.autostart_path(self.home).exists())
                    self.assertFalse((self.prefix / "pending-completion.json").exists())
                    self.assertTrue(self.active)
                    self.assertTrue(self.enabled)

    def test_pending_desktop_update_is_targeted_reviewed_and_not_repeated(self):
        self.desktop_update = "0.1.2-1"
        t3.install_desktop(self.desktop_config())
        self.assertEqual(self.desktop_version, "0.1.2-1")
        calls = [call for call in self.system_run.call_args_list
                 if call.args[0][:3] == ["/usr/bin/shelly", "update", "aur"]]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].args[0], ["/usr/bin/shelly", "update", "aur", "t3code-bin"])
        self.assertTrue(calls[0].kwargs["interactive"])
        self.events.clear()
        t3.install_desktop(self.desktop_config())
        self.assertFalse(any(cmd[1:3] == ["update", "aur"] for _, cmd in self.events))

    def test_deferred_system_upgrade_allows_only_verified_installed_desktop(self):
        from lib.package_update_errors import classify_pacman_failure, record_deferred_update

        config = self.desktop_config()
        record_deferred_update(config, scope="system_packages", step="upgrade",
                               failure=classify_pacman_failure("unable to lock database", 1))
        self.desktop_version = None
        with self.assertRaisesRegex(RuntimeError, "t3code-bin.*pacman -Syu"):
            self.stage_desktop(config)
        self.assertFalse(self.prefix.exists())
        self.assertFalse((self.home / ".cache").exists())

        self.desktop_version = "0.0.42-1"
        self.desktop_update = "0.1.2-1"
        with patch.object(t3, "desktop_package_issue", return_value="broken launcher"), \
                self.assertRaisesRegex(RuntimeError, "broken launcher"):
            self.stage_desktop(config)
        self.assertFalse(self.prefix.exists())
        with patch("sys.stdout", new_callable=io.StringIO) as output:
            self.stage_desktop(config)
        self.assertIn("deferred", output.getvalue())
        self.assertNotIn("checked through your AUR helper", output.getvalue())
        self.assertTrue((self.prefix / "pending-completion.json").is_file())
        self.assertFalse(any(cmd[0] in {"/usr/bin/shelly", "/usr/bin/paru", "/usr/bin/yay"}
                             for _, cmd in self.events))

    def test_desktop_update_failure_or_cancellation_preserves_previous_mode(self):
        target, content = self.legacy()
        for failure, message in (("aur", "AUR fixture"), ("aur-cancel", "did not change"),
                                 ("aur-query", "Cannot check AUR updates"),
                                 ("aur-json", "Cannot check AUR updates")):
            with self.subTest(failure=failure):
                self.failure = failure
                self.desktop_update = "0.1.2-1"
                self.events.clear()
                with self.assertRaisesRegex(RuntimeError, message):
                    t3.install_desktop(self.desktop_config())
                self.assertEqual(self.desktop_version, "0.0.42-1")
                self.assertTrue(self.active)
                self.assertTrue(self.enabled)
                self.assertEqual(self.unit.read_text(), content)
                self.assertEqual(self.binary.resolve(), target)
                self.assertFalse((self.prefix / "desktop-mode").exists())
                self.assertFalse((self.home / ".t3").exists())
                self.assertFalse(any(cmd[0] in {"/usr/bin/paru", "/usr/bin/yay"}
                                     for _, cmd in self.events))

    def test_paru_and_yay_check_and_update_only_the_selected_package(self):
        for helper in ("paru", "yay"):
            with self.subTest(helper=helper):
                self.desktop_version = "0.0.42-1"
                self.which.side_effect = lambda name, **kw: (
                    str(Path("/usr/bin") / name) if Path(name).name in {helper, "codex", "t3code", "AppRun"} else None
                )
                self.desktop_update = "0.1.2-1"
                self.events.clear()
                t3.install_desktop(self.desktop_config())
                query = ["/usr/bin/" + helper, "-Qua"]
                if helper == "yay":
                    query.append("--quiet")
                query.extend(["--color", "never", "--", "t3code-bin"])
                self.assertIn(("system", query), self.events)
                checked = next(call for call in reversed(self.system_run.call_args_list) if call.args[0] == query)
                self.assertEqual(checked.kwargs["env"]["LC_ALL"], "C.UTF-8")
                self.assertIn(("system", ["/usr/bin/" + helper, "-S", "--aur", "--needed", "--", "t3code-bin"]),
                              self.events)
                self.events.clear()
                t3.install_desktop(self.desktop_config())
                self.assertFalse(any("-S" in cmd for _, cmd in self.events))

    def test_paru_ignored_update_keeps_installed_desktop(self):
        self.which.side_effect = lambda name, **kw: (
            str(Path("/usr/bin") / name) if Path(name).name in {"paru", "codex", "t3code", "AppRun"} else None
        )
        self.desktop_update = "0.1.2-1"
        self.failure = "aur-ignored"
        t3.install_desktop(self.desktop_config())
        self.assertEqual(self.desktop_version, "0.0.42-1")
        self.assertFalse(any("-S" in cmd for _, cmd in self.events))
        query = next(call for call in self.system_run.call_args_list if "-Qua" in call.args[0])
        self.assertEqual(query.kwargs["env"]["LC_ALL"], "C.UTF-8")

    def test_existing_desktop_defers_upstream_aur_query_outage(self):
        from lib.package_update_errors import deferred_updates

        self.prefix.mkdir(parents=True, exist_ok=True)
        (self.prefix / "desktop-mode").write_text(t3._MARKER + "\n")
        config = self.desktop_config()
        original = self.system_command

        def network_fail(argv, **kwargs):
            if argv[:3] == ["/usr/bin/shelly", "list-updates", "aur"]:
                return subprocess.CompletedProcess(
                    argv, 1, "", "Could not resolve host: aur.archlinux.org\n",
                )
            return original(argv, **kwargs)

        self.system_run.side_effect = network_fail
        self.stage_desktop(config)
        self.assertEqual(deferred_updates(config)[0].scope, "t3code_desktop")
        self.assertEqual(deferred_updates(config)[0].failure.category, "upstream_network")
        self.assertTrue((self.prefix / "pending-completion.json").is_file())

    def test_existing_web_runtime_defers_upstream_npm_registry_outage(self):
        from lib.package_update_errors import deferred_updates
        from lib.remote_utils import CommandExecutionError

        target, content = self.legacy()
        config = self.config
        original = self.user_command

        def npm_outage(argv, home, **kwargs):
            if argv[:2] == ["npm", "install"]:
                raise CommandExecutionError(
                    "npm install", 1, "npm error code EAI_AGAIN\n",
                    result=subprocess.CompletedProcess(argv, 1, "", "npm error code EAI_AGAIN\n"),
                )
            return original(argv, home, **kwargs)

        self.user_run.side_effect = npm_outage
        self.stage_install(config)
        self.assertEqual(deferred_updates(config)[0].scope, "t3code_web")
        self.assertEqual(self.binary.resolve(), target)
        self.assertEqual(self.unit.read_text(), content)
        self.assertFalse((self.prefix / "pending-completion.json").exists())
        with patch.object(desktop, "queue_refresh") as queue:
            t3.finalize_setup(config)
        queue.assert_not_called()

    def test_t3_dry_runs_do_not_probe_install_or_change_files(self):
        for install, config in ((t3.install, self.config), (t3.install_desktop, self.desktop_config())):
            config.dry_run = True
            install(config)
        self.system_run.assert_not_called()
        self.user_run.assert_not_called()
        self.assertEqual(list(self.home.iterdir()), [])

    def test_autostart_conflict_stops_both_modes_before_mutations(self):
        path = desktop.autostart_path(self.home)
        path.parent.mkdir(parents=True)
        path.write_text("[Desktop Entry]\nExec=personal-command\n")
        path.chmod(0o600)  # Exercise unmanaged content independently of the host umask.
        for config in (self.desktop_config(), self.config):
            with self.assertRaisesRegex(ValueError, "unmanaged T3 desktop autostart"):
                t3.preflight(config)
        self.system_run.assert_not_called()
        self.user_run.assert_not_called()
        self.assertIn("personal-command", path.read_text())

    def test_desktop_rerun_keeps_one_autostart_entry(self):
        t3.install_desktop(self.desktop_config())
        path = desktop.autostart_path(self.home)
        inode = path.stat().st_ino
        t3.install_desktop(self.desktop_config())
        self.assertEqual(path.stat().st_ino, inode)
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_desktop_state_is_private_before_first_launch(self):
        t3.install_desktop(self.desktop_config())
        for path in (self.home / ".t3", self.home / ".t3/userdata"):
            self.assertEqual(path.stat().st_mode & 0o777, 0o700)
        self.assertFalse((self.home / ".t3/userdata/clerk-tokens.json").exists())

    def test_existing_credentials_are_protected_without_reading_or_replacing_data(self):
        userdata = self.home / ".t3/userdata"
        userdata.mkdir(parents=True)
        token = userdata / "clerk-tokens.json"
        token.write_text("credential fixture")
        token.chmod(0o666)
        database = userdata / "state.sqlite"
        database.write_text("history fixture")
        database.chmod(0o644)
        inode = token.stat().st_ino
        actual_read = Path.read_text

        def read(path, *args, **kwargs):
            self.assertNotIn(path, (token, database))
            return actual_read(path, *args, **kwargs)

        with patch.object(Path, "read_text", read):
            t3.install_desktop(self.desktop_config())
        self.assertEqual(token.stat().st_ino, inode)
        self.assertEqual(token.stat().st_mode & 0o777, 0o600)
        self.assertEqual(token.read_text(), "credential fixture")
        self.assertEqual(database.read_text(), "history fixture")
        self.assertEqual(database.stat().st_mode & 0o777, 0o644)

    def test_unsafe_desktop_state_stops_before_package_install_or_permission_changes(self):
        self.desktop_version = None
        root = self.home / ".t3"
        root.mkdir(mode=0o755)
        root.chmod(0o755)
        outside = self.home / "personal"
        outside.mkdir(mode=0o755)
        userdata = root / "userdata"
        userdata.symlink_to(outside)
        for operation in (t3.preflight, t3.install_desktop):
            with self.assertRaisesRegex(ValueError, "owned directories"):
                operation(self.desktop_config())
        self.assertEqual(root.stat().st_mode & 0o777, 0o755)
        self.assertTrue(userdata.is_symlink())
        self.assertFalse(any(cmd[0] == "/usr/bin/shelly" for _, cmd in self.events))
        userdata.unlink()
        userdata.mkdir()
        token = userdata / "clerk-tokens.json"
        token.symlink_to(outside / "missing-token")
        with self.assertRaises(ValueError):
            t3._protect_desktop_data(self.home)
        self.assertTrue(token.is_symlink())

    def test_foreign_owned_desktop_state_is_refused(self):
        with patch.object(t3.os, "getuid", return_value=os.getuid() + 1), self.assertRaises(ValueError):
            t3._protect_desktop_data(self.home)
        self.assertFalse((self.home / ".t3").exists())

    def test_missing_desktop_prefers_shelly_with_review_prompts(self):
        self.desktop_version = None
        t3.install_desktop(self.desktop_config())
        calls = [call for call in self.system_run.call_args_list
                 if call.args[0][0] in {"/usr/bin/shelly", "/usr/bin/paru", "/usr/bin/yay"}]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].args[0], ["/usr/bin/shelly", "install", "aur", "t3code-bin"])
        self.assertTrue(calls[0].kwargs["interactive"])

    def test_current_cachyos_with_only_shelly_passes_preflight_without_mutation(self):
        self.desktop_version = None
        self.which.side_effect = lambda name, **kw: "/usr/bin/shelly" if name == "shelly" else None
        t3.preflight(self.desktop_config())
        self.assertFalse(self.prefix.exists())
        self.assertFalse((self.home / ".cache").exists())
        self.assertTrue(all(cmd[:2] in (["pacman", "-Q"], ["pacman", "-Qqo"])
                            or cmd[:3] == ["systemctl", "--user", "show"]
                            for _, cmd in self.events))

    def test_shelly_cache_preserves_existing_files_and_permissions(self):
        cache = self.home / ".cache/Shelly"
        cache.mkdir(parents=True, mode=0o700)
        keep = cache / "existing-build"
        keep.write_text("keep")
        self.desktop_version = None
        t3.install_desktop(self.desktop_config())
        self.assertEqual(keep.read_text(), "keep")
        self.assertEqual(cache.stat().st_mode & 0o777, 0o700)

    def test_shelly_checks_and_prepares_xdg_and_default_cache(self):
        configured = self.home / "custom-cache"
        with patch.dict(os.environ, {"XDG_CACHE_HOME": str(configured)}):
            aur.prepare_cache(self.home)
            self.assertFalse(configured.exists())
            aur.prepare_cache(self.home, create=True)
        self.assertTrue((configured / "Shelly").is_dir())
        self.assertTrue((self.home / ".cache/Shelly").is_dir())

    def test_shelly_ignores_relative_xdg_cache_like_upstream(self):
        with patch.dict(os.environ, {"XDG_CACHE_HOME": "relative-cache"}):
            aur.prepare_cache(self.home, create=True)
        self.assertTrue((self.home / ".cache/Shelly").is_dir())
        self.assertFalse((self.home / "relative-cache").exists())

    def test_bad_shelly_cache_stops_preflight_before_install_or_web_changes(self):
        self.legacy()
        self.desktop_version = None
        cache = self.home / ".cache/Shelly"
        cache.mkdir(parents=True)
        # Model a cache owned by another UID without changing real ownership.
        actual_stat = Path.stat

        def cache_stat(path, *args, **kwargs):
            info = actual_stat(path, *args, **kwargs)
            if path == cache:
                fields = list(info)
                fields[4] = os.getuid() + 1
                return os.stat_result(fields)
            return info

        with patch.object(Path, "stat", cache_stat), \
                self.assertRaisesRegex(RuntimeError, "root-owned Shelly cache"):
            t3.preflight(self.desktop_config())
        with patch.object(t3.os, "access", return_value=False), \
                self.assertRaisesRegex(RuntimeError, "ls -ld"):
            t3.install_desktop(self.desktop_config())
        self.assertTrue(self.active)
        self.assertTrue(self.enabled)
        self.assertFalse(any(cmd[0] == "/usr/bin/shelly" for _, cmd in self.events))

    def test_shelly_cache_rejects_symlinks_and_files_without_replacing_them(self):
        self.desktop_version = None
        root = self.home / ".cache"
        root.mkdir()
        cache = root / "Shelly"
        outside = self.home / "personal"
        outside.mkdir()
        cache.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "Unsafe Shelly"):
            t3.preflight(self.desktop_config())
        self.assertTrue(cache.is_symlink())
        self.assertEqual(list(outside.iterdir()), [])
        cache.unlink()
        cache.write_text("keep")
        with self.assertRaisesRegex(ValueError, "Unsafe Shelly"):
            t3.install_desktop(self.desktop_config())
        self.assertEqual(cache.read_text(), "keep")

    def test_shelly_reports_unsearchable_parent_before_inspecting_children(self):
        root = self.home / ".cache"
        root.mkdir()
        with patch.object(t3.os, "access", side_effect=lambda path, mode: path != root), \
                self.assertRaisesRegex(RuntimeError, str(root)):
            aur.prepare_cache(self.home, create=True)
        self.assertFalse((root / "Shelly").exists())

    def test_missing_shelly_uses_available_alternative_helper(self):
        for available, expected in (({"paru", "yay"}, "paru"), ({"yay"}, "yay")):
            with self.subTest(available=available):
                self.desktop_version = None
                self.events.clear()
                self.which.side_effect = lambda name, **kw: (
                    str(Path("/usr/bin") / name) if Path(name).name in available | {"t3code", "AppRun", "codex"} else None
                )
                t3.install_desktop(self.desktop_config())
                self.assertIn(("system", ["/usr/bin/" + expected, "-S", "--aur", "--needed", "--", "t3code-bin"]),
                              self.events)
                self.assertFalse((self.home / ".cache/Shelly").exists())

    def test_installed_desktop_requires_helper_to_check_updates(self):
        self.which.side_effect = lambda name, **kw: "/usr/bin/" + name if name in {"t3code", "codex"} else None
        for operation in (t3.preflight, t3.install_desktop):
            with self.assertRaisesRegex(RuntimeError, "sudo pacman -Syu --needed paru"):
                operation(self.desktop_config())
        self.assertFalse(self.prefix.exists())
        self.assertFalse((self.home / ".cache/Shelly").exists())

    def test_missing_helper_fails_preflight_without_mutation(self):
        self.desktop_version = None
        self.which.return_value = None
        self.which.side_effect = None
        with self.assertRaisesRegex(RuntimeError, "sudo pacman -Syu --needed paru"):
            t3.preflight(self.desktop_config())
        self.assertFalse(self.prefix.exists())
        self.assertTrue(all(cmd[:2] == ["pacman", "-Q"] or cmd[:3] == ["systemctl", "--user", "show"]
                            for _, cmd in self.events))

    def test_failed_desktop_install_leaves_web_service_and_data_untouched(self):
        target, content = self.legacy()
        self.desktop_version = None
        self.failure = "aur"
        with self.assertRaisesRegex(RuntimeError, "AUR fixture") as raised:
            t3.install_desktop(self.desktop_config())
        self.assertIn("exit code 1", str(raised.exception))
        self.assertIn("shelly config get AurUrl", str(raised.exception))
        self.assertIn("shelly.log", str(raised.exception))
        self.assertIsInstance(raised.exception.__cause__, aur.CommandExecutionError)
        self.assertTrue(self.active)
        self.assertTrue(self.enabled)
        self.assertEqual(self.unit.read_text(), content)
        self.assertEqual(self.binary.resolve(), target)
        self.assertFalse((self.prefix / "desktop-mode").exists())
        self.assertFalse(any(cmd[0] in {"/usr/bin/paru", "/usr/bin/yay"} for _, cmd in self.events))

    def test_cancelled_desktop_install_does_not_disable_web_service(self):
        target, content = self.legacy()
        self.desktop_version = None
        self.failure = "aur-cancel"
        with self.assertRaisesRegex(RuntimeError, "without t3code-bin"):
            t3.install_desktop(self.desktop_config())
        self.assertTrue(self.active)
        self.assertTrue(self.enabled)
        self.assertEqual(self.unit.read_text(), content)
        self.assertEqual(self.binary.resolve(), target)
        self.assertFalse((self.prefix / "desktop-mode").exists())

    def test_web_desktop_web_switches_preserve_both_data_directories(self):
        desktop_data = self.home / ".t3/userdata/state.sqlite"
        desktop_data.parent.mkdir(parents=True)
        desktop_data.write_text("desktop data")
        t3.install(self.config)
        web_data = self.prefix / "data/userdata/statev2.sqlite"
        web_data.parent.mkdir(parents=True)
        web_data.write_bytes(_SQLITE_HEADER + b"web data")
        archive = web_data.with_name("state.sqlite")
        archive.write_text("old web data")
        t3.install_desktop(self.desktop_config())
        self.assertFalse(self.active)
        self.assertFalse(self.enabled)
        t3.install_desktop(self.desktop_config())
        self.assertFalse(self.active)
        self.assertTrue(desktop.autostart_path(self.home).exists())
        t3.install(self.config)
        self.assertTrue(self.active)
        self.assertTrue(self.enabled)
        self.assertFalse((self.prefix / "desktop-mode").exists())
        self.assertFalse(desktop.autostart_path(self.home).exists())
        self.assertEqual(desktop_data.read_text(), "desktop data")
        self.assertEqual(web_data.read_bytes(), _SQLITE_HEADER + b"web data")
        self.assertEqual(archive.read_text(), "old web data")

    def test_failed_web_switch_restores_desktop_selection(self):
        t3.install(self.config)
        t3.install_desktop(self.desktop_config())
        self.ui.side_effect = RuntimeError("startup failure")
        with self.assertRaisesRegex(RuntimeError, "startup failure"):
            t3.install(self.config)
        self.assertFalse(self.active)
        self.assertFalse(self.enabled)
        self.assertTrue((self.prefix / "desktop-mode").is_file())
        self.assertEqual(desktop.autostart_path(self.home).read_text(), desktop.AUTOSTART_ENTRY)

    def test_desktop_recovers_interrupted_web_activation_without_restarting_it(self):
        target, content = self.legacy()
        self.ui.side_effect = RuntimeError("UI fixture failure")
        actual_recover = t3._recover_activation

        def interrupt_recovery(prefix, unit, **kwargs):
            if (prefix / ".activation").exists():
                raise RuntimeError("interrupted recovery")
            return actual_recover(prefix, unit, **kwargs)

        with patch.object(t3, "_recover_activation", side_effect=interrupt_recovery), \
                self.assertRaisesRegex(RuntimeError, "recovery is incomplete"):
            t3.install(self.config)
        self.events.clear()
        t3.install_desktop(self.desktop_config())
        self.assertEqual(self.binary.resolve(), target)
        self.assertEqual(self.unit.read_text(), content)
        self.assertFalse(self.active)
        self.assertFalse(self.enabled)
        self.assertFalse(any("start" in cmd for _, cmd in self.events))
        self.assertFalse((self.prefix / ".activation").exists())
        self.assertTrue((self.prefix / "desktop-mode").is_file())

    def test_desktop_preserves_unmanaged_unit_and_marker(self):
        for path in (self.unit, self.prefix / "desktop-mode"):
            with self.subTest(path=path):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("personal content")
                with self.assertRaisesRegex(ValueError, "unmanaged"):
                    t3.install_desktop(self.desktop_config())
                self.assertEqual(path.read_text(), "personal content")
                path.unlink()
        self.system_run.assert_not_called()

    def test_effective_upstream_service_outside_home_is_never_adopted(self):
        self.system_run.return_value = subprocess.CompletedProcess([], 0,
            "LoadState=loaded\nFragmentPath=/usr/lib/systemd/user/t3code.service\nDropInPaths=\nActiveState=inactive\n", "")
        self.system_run.side_effect = None
        for config in (self.config, self.desktop_config()):
            with self.assertRaisesRegex(RuntimeError, "original installer"):
                t3.preflight(config)
        self.assertFalse(self.prefix.exists())
        self.assertTrue(all(call.args[0][:3] == ["systemctl", "--user", "show"]
                            for call in self.system_run.call_args_list))

    def test_unmanaged_overrides_fail_before_runtime_or_package_install(self):
        self.legacy()
        actual = self.system_command
        for replacement in (
            "LoadState=masked\nFragmentPath=/dev/null\nDropInPaths=\nActiveState=inactive\n",
            f"LoadState=loaded\nFragmentPath={self.unit}\nDropInPaths=/etc/systemd/user/service.d/override.conf\nActiveState=active\n",
        ):
            def command(argv, **kwargs):
                if argv[:4] == ["systemctl", "--user", "show", t3.T3_SERVICE]:
                    return subprocess.CompletedProcess(argv, 0, replacement, "")
                return actual(argv, **kwargs)
            self.system_run.side_effect = command
            for install, config in ((t3.install, self.config), (t3.install_desktop, self.desktop_config())):
                with self.assertRaisesRegex(RuntimeError, "overridden"):
                    install(config)
            self.assertTrue(self.active)
        self.user_run.assert_not_called()

    def test_unloaded_local_dropin_is_preserved_and_rejected(self):
        dropin = self.unit.with_name(t3.T3_SERVICE + ".d") / "override.conf"
        dropin.parent.mkdir(parents=True)
        dropin.write_text("[Service]\nEnvironment=T3CODE_STATE_DIR=/personal\n")
        with self.assertRaisesRegex(RuntimeError, "drop-ins"):
            t3.install(self.config)
        self.assertTrue(dropin.is_file())
        self.system_run.assert_not_called()

    def test_desktop_does_not_record_success_if_service_did_not_stop(self):
        self.legacy()
        def command(argv, **kwargs):
            if "disable" in argv:
                return subprocess.CompletedProcess(argv, 0, "", "")
            return self.system_command(argv, **kwargs)
        self.system_run.side_effect = command
        with self.assertRaisesRegex(RuntimeError, "service stopped"):
            t3.install_desktop(self.desktop_config())
        self.assertFalse((self.prefix / "desktop-mode").exists())

    def test_exec_arguments_escape_systemd_environment_expansion(self):
        self.assertEqual(t3._unit_exec_quote("/home/a$USER/%/t3"), '"/home/a$$USER/%%/t3"')


class T3UITests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.clock = 0.0
        stack.enter_context(patch.object(t3.time, "monotonic", side_effect=lambda: self.clock))
        self.sleep = stack.enter_context(patch.object(t3.time, "sleep", side_effect=self.advance))
        self.system = stack.enter_context(patch.object(t3, "run", side_effect=self.system_command))
        self.opener = stack.enter_context(patch.object(t3.urllib.request, "build_opener"))
        self.output = stack.enter_context(patch("sys.stdout", new_callable=io.StringIO))
        self.response = MagicMock()
        self.response.__enter__.return_value.status = 200
        self.response.__enter__.return_value.geturl.return_value = "http://127.0.0.1:3773/"
        self.opener.return_value.open.return_value = self.response

    def advance(self, seconds):
        self.clock += seconds

    @staticmethod
    def system_command(argv, **kwargs):
        output = "InvocationID=" + "a" * 32 + "\nActiveState=active\n" if "show" in argv else ""
        return subprocess.CompletedProcess(argv, 0, output, "")

    def test_ui_check_requires_consecutive_direct_successes_and_labels_its_limit(self):
        responses = []
        for status, url in [(200, "http://127.0.0.1:3773/"),
                            (202, "http://127.0.0.1:3773/"),
                            (200, "http://example.com/"),
                            (200, "http://127.0.0.1:3773/pair"),
                            *[(200, "http://127.0.0.1:3773/")] * 2]:
            item = MagicMock()
            item.__enter__.return_value.status = status
            item.__enter__.return_value.geturl.return_value = url
            responses.append(item)
        self.opener.return_value.open.side_effect = responses
        t3._wait_for_ui("http://127.0.0.1:3773/")
        self.assertEqual(self.opener.call_args.args[0].proxies, {})
        self.assertEqual(self.opener.return_value.open.call_count, 6)
        self.assertIn("still require a client test", self.output.getvalue())
        self.assertNotIn("Code ready", self.output.getvalue())

    def test_slow_migration_can_finish_after_the_old_readiness_window(self):
        self.opener.return_value.open.side_effect = [
            *[urllib.error.URLError("migration in progress") for _ in range(65)],
            self.response, self.response, self.response,
        ]
        t3._wait_for_ui("http://127.0.0.1:3773/")
        self.assertGreaterEqual(self.clock, 65)
        self.assertIn("Waiting for T3 Code startup (30s", self.output.getvalue())
        self.assertIn("Waiting for T3 Code startup (60s", self.output.getvalue())
        self.assertFalse(any("stop" in call.args[0] for call in self.system.call_args_list))

    def test_service_restart_or_unavailable_invocation_resets_successes(self):
        for interruption in ("b" * 32, "", "invalid"):
            with self.subTest(interruption=interruption):
                invocations = iter(["a" * 32, "a" * 32, interruption, "b" * 32, "b" * 32, "b" * 32])
                def command(argv, **kwargs):
                    output = "InvocationID=" + next(invocations) + "\nActiveState=active\n" if "show" in argv else ""
                    return subprocess.CompletedProcess(argv, 0, output, "")
                self.system.side_effect = command
                self.opener.return_value.open.reset_mock()
                t3._wait_for_ui("http://127.0.0.1:3773/")
                expected = 5 if interruption == "b" * 32 else 6
                self.assertEqual(self.opener.return_value.open.call_count, expected)

    def test_migration_timeout_is_bounded(self):
        self.opener.return_value.open.side_effect = urllib.error.URLError("migration in progress")
        with patch.object(t3, "_T3_READINESS_TIMEOUT", 3), \
                self.assertRaisesRegex(RuntimeError, "within 3 seconds"):
            t3._wait_for_ui("http://127.0.0.1:3773/")
        self.assertEqual(self.clock, 3)
        self.assertEqual(self.opener.return_value.open.call_count, 3)

    def test_service_exit_during_final_http_probe_never_reports_success(self):
        observations = 0

        def command(argv, **kwargs):
            nonlocal observations
            if "show" in argv:
                observations += 1
                # systemd retains InvocationID even after the process exits.
                output = ("InvocationID=" + "a" * 32 + "\nActiveState=" +
                          ("failed" if observations == 3 else "active") + "\n")
                return subprocess.CompletedProcess(argv, 0, output, "")
            return self.system_command(argv, **kwargs)

        self.system.side_effect = command
        with patch.object(t3, "_T3_READINESS_TIMEOUT", 3), self.assertRaises(RuntimeError):
            t3._wait_for_ui("http://127.0.0.1:3773/")
        self.assertNotIn("HTTP UI reachable", self.output.getvalue())

    def test_slow_final_http_probe_cannot_pass_after_deadline(self):
        def response(*args, **kwargs):
            if self.opener.return_value.open.call_count == 3:
                self.advance(2)
            return self.response

        self.opener.return_value.open.side_effect = response
        with patch.object(t3, "_T3_READINESS_TIMEOUT", 3), self.assertRaisesRegex(RuntimeError, "within 3 seconds"):
            t3._wait_for_ui("http://127.0.0.1:3773/")
        self.assertNotIn("HTTP UI reachable", self.output.getvalue())

    def test_failed_service_stops_waiting_without_http_or_sleep(self):
        def command(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 3 if "is-active" in argv else 0, "", "")
        self.system.side_effect = command
        with self.assertRaisesRegex(RuntimeError, "systemd reports a failed service"):
            t3._wait_for_ui("http://127.0.0.1:3773/")
        self.opener.return_value.open.assert_not_called()
        self.sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()

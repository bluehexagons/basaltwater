"""Issue 106 software: mocked package operations, no live installs or launches."""

from __future__ import annotations

from contextlib import ExitStack
import os
from pathlib import Path
import shlex
from subprocess import CompletedProcess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import basaltwater
import remote_setup
from common import cachyos_aur as aur
from common import cachyos_software as software
from common import cachyos_steps as steps
from lib.cachyos import cachyos_config_from_args
from lib.config import SetupConfig
from lib.system_types import get_steps_for_system_type


FLAGS = ("--material-maker", "--etcher", "--butler", "--steamcmd")


class SoftwareTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.parser, _, _ = basaltwater.create_basaltwater_parser()

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.home = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.stack.enter_context(patch.object(software, "_home", return_value=self.home))
        self.stack.enter_context(patch.object(software.os, "geteuid", return_value=1000))
        self.stack.enter_context(patch.object(software, "is_dry_run", return_value=False))
        self.stack.enter_context(patch.dict(software.os.environ, {"XDG_CACHE_HOME": ""}))
        self.which = self.stack.enter_context(patch.object(software.shutil, "which", side_effect=
            lambda name, **kw: "/usr/bin/" + name if name == "shelly" or name in self.installed
            or (name == "material-maker" and "material-maker-bin" in self.installed) else None))
        self.installed = {}
        self.events = []
        self.run = self.stack.enter_context(patch.object(aur, "run", side_effect=self.command))
        self.stack.enter_context(patch.object(steps, "run", self.run))
        self.stack.enter_context(patch.object(software, "run", self.run))

    def config(self, *options):
        return cachyos_config_from_args(self.parser.parse_args([
            "setup", "agent_cachyos", "localhost", "human", "--agent-tool", "codex", *options,
        ]))

    def command(self, argv, **kwargs):
        self.events.append((argv, kwargs))
        if argv == ["pacman", "-Qq"]:
            return CompletedProcess(argv, 0, "pacman\n" + "\n".join(self.installed), "")
        if argv[:2] == ["pacman", "-Q"]:
            package = argv[-1]
            return CompletedProcess(argv, 0 if package in self.installed else 1,
                                    f"{package} {self.installed[package]}\n" if package in self.installed else "")
        if argv[:2] == ["pacman", "-Qqo"]:
            name = Path(argv[-1]).name
            package = "material-maker-bin" if name == "material-maker" and "material-maker-bin" in self.installed else name
            return CompletedProcess(argv, 0, package + "\n")
        if argv[0] == "/usr/bin/shelly":
            self.assertTrue(kwargs["interactive"])
            self.assertTrue((self.home / ".cache/Shelly").is_dir())
            self.installed[argv[-1]] = "1.2-1"
            return CompletedProcess(argv, 0, "")
        self.fail(f"Unexpected host operation: {argv}")

    def test_flags_roundtrip_and_other_profiles_reject_them(self):
        config = self.config(*FLAGS)
        reconstructed = cachyos_config_from_args(self.parser.parse_args(shlex.split(" ".join(config.to_setup_command()))[1:]))
        restored = SetupConfig.from_dict("localhost", "agent_cachyos", config.to_dict())
        for flag in FLAGS:
            field = "install_" + flag[2:].replace("-", "_")
            self.assertTrue(getattr(reconstructed, field))
            self.assertTrue(getattr(restored, field))
            self.assertIn(flag, config.to_remote_args())
            with self.assertRaisesRegex(ValueError, "agent_cachyos"):
                SetupConfig(host="localhost", username="human", system_type="server_lite", **{field: True})
            self.assertFalse(getattr(self.config(flag, "--no-" + flag[2:]), field))

    def test_repository_package_mapping_and_existing_graphics_dependencies(self):
        config = self.config(*FLAGS, "--godot", "--blender", "--gimp", "--inkscape", "--krita",
                             "--remmina", "--sunshine", "--moonlight")
        with patch.object(steps, "_home", return_value=self.home):
            packages = steps.cachyos_packages(config)
        for package in ("etcher-bin", "godot", "blender", "libdecor", "gimp", "inkscape", "krita",
                        "remmina", "freerdp", "libvncserver", "spice-gtk", "gtk-vnc", "libsecret",
                        "sunshine", "moonlight-qt", "lib32-glibc", "lib32-gcc-libs"):
            self.assertIn(package, packages)
        for package in ("material-maker-bin", "butler", "steamcmd"):
            self.assertNotIn(package, packages)
        self.assertFalse(any("nvidia" in package or "cuda" in package for package in packages))

    def test_optional_step_comes_after_dependencies_before_readiness_and_save(self):
        self.assertNotIn(software.install_software, [step for _, step in get_steps_for_system_type(self.config())])
        functions = [step for _, step in get_steps_for_system_type(self.config(*FLAGS))]
        self.assertLess(functions.index(steps.install_cachyos_packages), functions.index(software.install_software))
        self.assertLess(functions.index(software.install_software), functions.index(steps.report_cachyos_readiness))
        self.assertIs(functions[-1], steps.save_cachyos_setup)

    def test_preflight_only_queries_and_does_not_create_cache(self):
        software.preflight_software(self.config(*FLAGS))
        self.assertTrue(all(command[:2] in (["pacman", "-Q"], ["pacman", "-Qq"], ["pacman", "-Qqo"])
                            for command, _ in self.events))
        self.assertEqual(list(self.home.iterdir()), [])

    def test_failed_or_conflicting_pacman_queries_do_not_start_an_aur_install(self):
        for inventory in (CompletedProcess([], 1, "", "database failure"),
                          CompletedProcess([], 0, "pacman\n", "partial inventory"),
                          CompletedProcess([], 0, "pacman\nbutler\n", "")):
            with self.subTest(inventory=inventory), patch.object(aur, "install_command") as helper:
                self.run.side_effect = [CompletedProcess([], 1, "", "error: package 'butler' was not found"), inventory]
                with self.assertRaisesRegex(RuntimeError, "pacman"):
                    software.install_software(self.config("--butler"))
                helper.assert_not_called()

    def test_material_maker_query_distinguishes_sync_warnings_and_local_failures(self):
        sync = 'error: example-repo: signature from "Example" is invalid\n'
        self.run.side_effect = [
            CompletedProcess([], 0, "material-maker-bin 1.8-1\n", sync),
            CompletedProcess([], 0, "material-maker-bin 1.8-1\n", sync + "error: local database is inconsistent"),
            CompletedProcess([], 1, "", "error: failed to initialize alpm library"),
            CompletedProcess([], 0, "different-package 1.8-1\n", ""),
        ]
        self.assertEqual(aur.package_version("material-maker-bin"), "1.8-1")
        for detail in ("local database is inconsistent", "failed to initialize alpm", "expected exactly one"):
            with self.assertRaisesRegex(RuntimeError, rf"pacman -Q -- material-maker-bin .*{detail}") as error:
                aur.package_version("material-maker-bin")
            self.assertNotIn("example-repo", str(error.exception))
        self.assertEqual(self.run.call_count, 4)

    def test_install_keeps_review_prompts_and_rerun_does_not_upgrade(self):
        config = self.config(*FLAGS)
        software.install_software(config)
        calls = [command for command, _ in self.events if command[0] == "/usr/bin/shelly"]
        self.assertEqual(calls, [["/usr/bin/shelly", "install", "aur", package]
                                 for package in ("material-maker-bin", "butler", "steamcmd")])
        self.events.clear()
        software.install_software(config)
        self.assertTrue(all(command[0] == "pacman" for command, _ in self.events))

    def test_installed_source_material_maker_retained_without_helper(self):
        self.installed["material-maker"] = "1.6-1"
        self.which.side_effect = lambda name, **kw: "/usr/bin/material-maker" if name == "material-maker" else None
        software.install_software(self.config("--material-maker"))
        self.assertNotIn("material-maker-bin", self.installed)
        self.assertEqual(list(self.home.iterdir()), [])

    def test_deferred_upgrade_retains_installed_aur_tools_but_blocks_new_builds(self):
        from lib.package_update_errors import classify_pacman_failure, record_deferred_update

        config = self.config("--material-maker", "--butler")
        record_deferred_update(config, scope="system_packages", step="upgrade",
                               failure=classify_pacman_failure("unable to lock database", 1))
        self.installed["material-maker"] = "1.6-1"
        with self.assertRaisesRegex(RuntimeError, "butler.*pacman -Syu"):
            software.install_software(config)
        self.assertEqual(list(self.home.iterdir()), [])
        self.installed["butler"] = "15.31.0-1"
        software.install_software(config)
        software.report_software_readiness(config)
        self.assertTrue(all(command[0] == "pacman" for command, _ in self.events))

    def test_external_tool_is_not_replaced(self):
        self.which.side_effect = lambda name, **kw: "/personal/bin/butler" if name == "butler" else None
        with self.assertRaisesRegex(ValueError, "original manager"):
            software.install_software(self.config("--butler"))
        self.assertTrue(all(command[0] == "pacman" for command, _ in self.events))

    def test_missing_helper_fails_before_mutation(self):
        self.which.side_effect = None
        self.which.return_value = None
        with self.assertRaisesRegex(RuntimeError, "requires Shelly"):
            software.preflight_software(self.config("--butler"))
        self.assertEqual(list(self.home.iterdir()), [])

    def test_unowned_aur_helper_stops_preflight_before_install(self):
        self.which.side_effect = lambda name, **kw: "/personal/bin/shelly" if name == "shelly" else None
        self.run.side_effect = lambda argv, **kw: (CompletedProcess(argv, 1, "")
            if argv[:2] == ["pacman", "-Qqo"] else self.command(argv, **kw))
        with self.assertRaisesRegex(RuntimeError, "not owned"):
            software.preflight_software(self.config("--butler"))
        self.assertEqual(list(self.home.iterdir()), [])
        self.assertFalse(any(command[0] == "/personal/bin/shelly" for command, _ in self.events))

    def test_installed_package_missing_or_shadowed_command_fails_preflight(self):
        self.installed["butler"] = "15.31.0-1"
        self.which.side_effect = None
        self.which.return_value = None
        with self.assertRaisesRegex(RuntimeError, "executable missing"):
            software.preflight_software(self.config("--butler"))
        self.which.return_value = "/personal/bin/butler"
        self.run.side_effect = lambda argv, **kw: (CompletedProcess(argv, 1, "")
            if argv[:2] == ["pacman", "-Qqo"] else self.command(argv, **kw))
        with self.assertRaisesRegex(RuntimeError, "not owned"):
            software.preflight_software(self.config("--butler"))
        self.assertEqual(list(self.home.iterdir()), [])

    def test_cancelled_install_is_not_success(self):
        self.run.side_effect = lambda argv, **kw: (CompletedProcess(argv, 0, "")
            if argv[0] == "/usr/bin/shelly" else self.command(argv, **kw))
        with self.assertRaisesRegex(RuntimeError, "cancellation is not success"):
            software.install_software(self.config("--butler"))

    def test_failed_helper_does_not_try_another_source(self):
        self.run.side_effect = lambda argv, **kw: (_ for _ in ()).throw(
            aur.CommandExecutionError("shelly", 1, "fixture")) if argv[0] == "/usr/bin/shelly" else self.command(argv, **kw)
        with self.assertRaisesRegex(RuntimeError, "AUR installation failed"):
            software.install_software(self.config("--butler"))
        self.assertEqual(len([call for call in self.run.call_args_list if call.args[0][0] != "pacman"]), 1)

    def test_readiness_does_not_launch_self_updaters_or_gui(self):
        self.installed.update(butler="15.31.0-1", steamcmd="latest-7")
        self.which.side_effect = lambda name, **kw: "/usr/bin/" + name
        software.report_software_readiness(self.config("--butler", "--steamcmd"))
        self.assertTrue(all(command[:2] in (["pacman", "-Q"], ["pacman", "-Qqo"]) for command, _ in self.events))
        self.run.return_value = CompletedProcess([], 0, "wrong-owner\n")
        self.run.side_effect = None
        with patch.object(software, "installed_package", return_value="butler"), \
                self.assertRaisesRegex(RuntimeError, "not owned"):
            software.report_software_readiness(self.config("--butler"))

    def test_preview_never_probes_or_installs(self):
        config = self.config(*FLAGS, "--dry-run")
        software.preflight_software(config)
        software.install_software(config)
        self.assertEqual(remote_setup.run_cachyos_setup(config), 0)
        self.run.assert_not_called()
        self.assertEqual(list(self.home.iterdir()), [])

    def test_invalid_package_input_rejected_before_host_commands(self):
        with self.assertRaises(ValueError):
            aur.install_command(self.home, "butler; false")
        with self.assertRaises(ValueError):
            aur.package_version("../../bad")
        self.run.assert_not_called()

    def test_foreign_owned_shelly_checkout_stops_before_helper_execution(self):
        checkout = self.home / ".cache/Shelly/butler"
        metadata = checkout / ".git"
        metadata.mkdir(parents=True)
        keep = checkout / "PKGBUILD"
        keep.write_text("local edits")
        actual_stat = Path.stat
        for foreign in (checkout, metadata):
            def checkout_stat(path, *args, **kwargs):
                info = actual_stat(path, *args, **kwargs)
                if path == foreign:
                    fields = list(info)
                    fields[4] = os.getuid() + 1
                    return os.stat_result(fields)
                return info

            for operation in (
                lambda: software.preflight_software(self.config("--butler")),
                lambda: aur.update_command(self.home, "butler"),
                lambda: aur.install_package(["/usr/bin/shelly", "install", "aur", "butler"], self.home,
                                            config=self.config("--butler")),
            ):
                with self.subTest(foreign=foreign, operation=operation), \
                        patch.object(Path, "stat", checkout_stat), \
                        self.assertRaisesRegex(RuntimeError, "root-owned checkout"):
                    operation()
        self.assertFalse(any(command[0] == "/usr/bin/shelly" for command, _ in self.events))
        self.assertEqual(keep.read_text(), "local edits")
        software.preflight_software(self.config("--butler"))

    def test_shelly_checkout_checks_selected_package_and_rejects_unsafe_paths(self):
        checkout = self.home / ".cache/Shelly/butler"
        checkout.parent.mkdir(parents=True)
        outside = self.home / "personal"
        outside.mkdir()
        checkout.symlink_to(outside, target_is_directory=True)
        # A different package's cache does not prevent this selection.
        aur.install_command(self.home, "steamcmd")
        with self.assertRaisesRegex(ValueError, "Unsafe Shelly AUR checkout"):
            software.preflight_software(self.config("--butler"))
        self.assertTrue(checkout.is_symlink())
        checkout.unlink()
        checkout.mkdir()
        metadata = checkout / ".git"
        metadata.write_text("keep")
        with self.assertRaisesRegex(ValueError, "Unsafe Shelly AUR checkout"):
            software.preflight_software(self.config("--butler"))
        self.assertEqual(metadata.read_text(), "keep")
        self.assertEqual(list(outside.iterdir()), [])
        self.assertFalse(any(command[0] == "/usr/bin/shelly" for command, _ in self.events))

    def test_doctor_reports_source_variant_and_publishing_without_launching_them(self):
        from lib import cachyos_doctor as doctor

        config = self.config(*FLAGS, "--godot")
        versions = {"material-maker": "1.6-1", "butler": "15.31.0-1",
                    "steamcmd": "latest-7", "etcher-bin": "2.1.7-1"}
        def probe(argv, uid):
            if argv[:2] == ["/usr/bin/pacman", "-Qqo"]:
                return "ok", Path(argv[-1]).name + "\n"
            if argv[:2] == ["/usr/bin/pacman", "-Q"]:
                return "ok", "".join(f"{name} {versions[name]}\n" for name in argv[3:] if name in versions)
            return "ok", "4.7.2\n"
        with ExitStack() as stack:
            stack.enter_context(patch.object(doctor, "is_cachyos", return_value=True))
            stack.enter_context(patch.object(doctor.platform, "machine", return_value="x86_64"))
            stack.enter_context(patch.object(doctor.os, "getuid", return_value=1000))
            stack.enter_context(patch.object(doctor.pwd, "getpwuid", return_value=SimpleNamespace(pw_name="human", pw_dir=str(self.home))))
            stack.enter_context(patch.object(doctor, "_owned_socket", return_value=False))
            stack.enter_context(patch.object(doctor.shutil, "which", side_effect=lambda name, **kw: "/usr/bin/" + name))
            probes = stack.enter_context(patch.object(doctor, "_probe", side_effect=probe))
            stack.enter_context(patch("lib.cachyos_health.collect_host_health", return_value=[]))
            stack.enter_context(patch("lib.cachyos_health.collect_package_config_health", return_value=[]))
            stack.enter_context(patch("lib.cachyos_health.collect_weekly_cleanup_health", return_value=[]))
            stack.enter_context(patch("lib.cachyos_health.collect_network_health", return_value=[]))
            records = {item["name"]: item for item in doctor.collect_cachyos_doctor(config=config)["capabilities"]}
        for name in ("software.material-maker", "software.butler", "software.steamcmd",
                     "tool.material-maker", "tool.butler", "tool.steamcmd", "package.etcher-bin", "tool.godot"):
            self.assertEqual(records[name]["state"], "available")
            self.assertTrue(records[name]["selected"])
        self.assertEqual(records["software.material-maker"]["version"], "1.6-1")
        self.assertFalse(any(Path(call.args[0][0]).name in {"butler", "steamcmd", "material-maker", "etcher"}
                             for call in probes.call_args_list))


if __name__ == "__main__":
    unittest.main()

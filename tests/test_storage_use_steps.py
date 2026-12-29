"""Tests for keeping caches and captures on a VM data disk."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import basaltwater
from common import storage_use_steps as steps
from lib.arg_parser import create_setup_argument_parser
from lib.config import SetupConfig
from lib.setup_common import _normalize_provisioned_target
from lib.setup_rules.virtual_machines import validate_hosted_flags
from lib.system_types import get_steps_for_system_type
from lib.vm_storage import storage_uses
import remote_setup

BROWSERS = ".cache/ms-playwright"
CAPTURES = ".local/state/basaltwater/browser-tests"


def _config(uses, *, mounts=None, caches=None, **values):
    return SetupConfig(**{
        "host": "example-host", "username": "agent", "system_type": "agent_vm", "machine_type": "vm",
        "storage_mounts": mounts or [["storage", "/mnt/storage"]], "storage_caches": caches,
        "storage_uses": uses, **values,
    })


class TestStorageUses(unittest.TestCase):
    def selected(self, uses, **values):
        return {use: mount.name for use, mount in storage_uses(_config(uses, **values)).items()}

    def test_a_disk_without_a_named_use_takes_caches_only_behind_an_ssd(self):
        self.assertEqual(self.selected([["storage"]]), {"artifacts": "storage"})
        self.assertEqual(self.selected([["storage"]], caches=[["storage", "fast"]]),
                         {"caches": "storage", "artifacts": "storage"})
        self.assertEqual(self.selected([["storage", "caches"]]), {"caches": "storage"})
        for empty in (None, []):
            self.assertEqual(self.selected(empty), {})

    def test_each_use_may_have_its_own_disk(self):
        mounts = [["bulk", "/mnt/bulk"], ["fast", "/mnt/fast"]]
        self.assertEqual(self.selected([["bulk", "artifacts"], ["fast", "caches"]], mounts=mounts),
                         {"artifacts": "bulk", "caches": "fast"})

    def test_unusable_requests_are_rejected(self):
        for uses, values, message in (
            ([["typo"]], {}, "matching --storage-mount"),
            ([["storage", "logs"]], {}, "accepts caches and artifacts"),
            ([["storage", "caches", "caches"]], {}, "more than once"),
            ([["storage"], ["other"]], {"mounts": [["storage", "/mnt/a"], ["other", "/mnt/b"]]}, "more than once"),
            ([["storage"]], {"mounts": [["storage", "/home"]]}, "separate from /home"),
            ([["storage"]], {"username": "root"}, "non-root"),
            ([["storage"]], {"machine_type": "hardware"}, "managed Debian VM"),
        ):
            with self.subTest(uses=uses, values=values), self.assertRaisesRegex(ValueError, message):
                self.selected(uses, **values)


class TestSetupPlan(unittest.TestCase):
    def test_option_reaches_the_guest_and_can_be_changed_later(self):
        parser, _, _ = basaltwater.create_basaltwater_parser()
        guest_parser = create_setup_argument_parser("test", for_remote=True)
        key = Path(self.enterContext(tempfile.TemporaryDirectory())) / "fixture-key"
        key.write_text("fixture private key")
        key.with_suffix(".pub").write_text("fixture public key")
        args = parser.parse_args([
            "setup", "agent_vm", "192.168.20.43/24", "agent", "--provision-on", "pve1", "--base", "debian-13",
            "--key", str(key), "--memory", "4G", "--storage", "root", "local-lvm", "32G",
            "--storage", "storage", "bulk-lvm", "256G", "--storage-mount", "storage", "/mnt/storage",
            "--storage-use", "storage", "caches", "artifacts",
        ])
        config = SetupConfig.from_args(args, "agent_vm")
        _normalize_provisioned_target(config)
        validate_hosted_flags(config)

        def guest_of(source):
            command = shlex.split(" ".join(source.to_remote_args()))
            with patch.object(remote_setup, "resolve_machine_type", return_value="vm"):
                return remote_setup.config_from_remote_args(guest_parser.parse_args(command))

        saved = SetupConfig.from_dict(config.host, config.system_type, config.to_dict())
        self.assertIn("--storage-use storage caches artifacts", saved.to_setup_command())
        guest = guest_of(saved)
        self.assertEqual(guest.storage_uses, [["storage", "caches", "artifacts"]])
        plan = [step for _, step in get_steps_for_system_type(guest)]
        placing = plan.index(steps.configure_storage_uses)
        names = [step.__name__ for step in plan]
        self.assertLess(names.index("setup_user"), placing)
        self.assertLess(names.index("setup_vm_storage"), placing)
        self.assertLess(placing, names.index("install_cli_tools"))

        for flags, selection, option in (
            ([], [["storage", "caches", "artifacts"]], "--storage-use storage caches artifacts"),
            (["--storage-use", "storage", "artifacts"], [["storage", "artifacts"]], "--storage-use storage artifacts"),
            (["--no-storage-use"], [], "--no-storage-use"),
        ):
            with self.subTest(flags=flags):
                patch_args = parser.parse_args(["patch", saved.host, saved.username, *flags])
                with patch.object(basaltwater, "load_setup_command", return_value=saved), \
                        patch.object(basaltwater, "_execute_patch_config", return_value=0) as apply:
                    self.assertEqual(basaltwater.run_patch_command(patch_args), 0)
                updated = apply.call_args.args[0]
                replay = SetupConfig.from_dict(updated.host, updated.system_type, updated.to_dict())
                self.assertEqual(replay.storage_uses, selection)
                self.assertIn(option, replay.to_setup_command())
                self.assertEqual(guest_of(replay).storage_uses, selection)
                self.assertIn(steps.configure_storage_uses, dict(get_steps_for_system_type(guest_of(replay))).values())

        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            parser.parse_args(["patch", saved.host, saved.username, "--storage-use", "storage", "--no-storage-use"])

    def test_a_setup_saved_before_the_option_is_left_alone(self):
        record = _config(None).to_dict()
        record.pop("storage_uses", None)
        saved = SetupConfig.from_dict("example-host", "agent_vm", record)
        self.assertIsNone(saved.storage_uses)
        self.assertNotIn("storage-use", saved.to_setup_command())
        self.assertNotIn(steps.configure_storage_uses, dict(get_steps_for_system_type(saved)).values())
        with patch.object(steps, "run") as run:
            steps.configure_storage_uses(saved)
        run.assert_not_called()


@unittest.skipUnless(shutil.which("rsync"), "rsync is not installed")
class TestPlacement(unittest.TestCase):
    """Run the real copies. Symlinks stand in for the bind mounts."""

    def setUp(self):
        base = Path(os.path.realpath(self.enterContext(tempfile.TemporaryDirectory())))
        self.home, self.units = base / "home/agent", base / "units"
        self.disks = {name: base / name for name in ("storage", "second")}
        for path in (self.home, self.units, *self.disks.values()):
            path.mkdir(parents=True)
        self.account = SimpleNamespace(pw_name="agent", pw_dir=str(self.home), pw_uid=os.getuid(), pw_gid=os.getgid())
        self.busy, self.stuck, self.fail_on, self.commands = set(), False, None, []
        self.failure: type[BaseException] = RuntimeError
        self.enterContext(patch.object(steps, "UNIT_DIR", str(self.units)))
        for name, function in (
            ("run", self.run_command), ("is_dry_run", lambda: False), ("missing_packages", lambda _names: []),
            ("assert_declared_storage_mount", lambda _config, _path: None),
            ("_systemd_mount_unit", lambda path: path.strip("/").replace("/", "-") + ".mount"),
            ("process_uses_path", lambda path, **_options: path in self.busy),
        ):
            self.enterContext(patch.object(steps, name, function))
        self.enterContext(patch.object(steps.pwd, "getpwnam", return_value=self.account))
        self.enterContext(patch.object(steps.os.path, "ismount", side_effect=os.path.islink))
        self.enterContext(patch.object(steps.os, "chown"))

    def run_command(self, command, *, check=True, cwd=None, capture_output=False):
        self.commands.append(command)
        if self.fail_on is not None and self.fail_on(command):
            raise self.failure("Interrupted")
        if command[0] == "systemctl":
            return self.systemctl(command[1:])
        if command[0] != "/usr/bin/du":
            # Links in the home must never redirect root.
            self.assertEqual(command[:4], ["/usr/sbin/runuser", "-u", "agent", "--"])
            command = command[4:]
        return subprocess.run(command, check=check, cwd=cwd, capture_output=True, text=True)

    def systemctl(self, arguments):
        if arguments[0] in {"enable", "stop"}:
            text = (self.units / arguments[-1]).read_text()
            fields = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
            path = Path(fields["Where"])
            hidden = path.with_name(path.name + ".hidden")
            if arguments[0] == "enable" and not path.is_symlink():
                path.rename(hidden)
                path.symlink_to(fields["What"])
            elif arguments[0] == "stop" and path.is_symlink() and not self.stuck:
                path.unlink()
                hidden.rename(path)
        return SimpleNamespace(returncode=0, stdout="")

    def place(self, uses):
        config = _config(uses, mounts=[[name, str(path)] for name, path in self.disks.items()])
        with redirect_stdout(StringIO()) as output:
            steps.configure_storage_uses(config)
        return output.getvalue()

    def on_disk(self, relative, disk="storage"):
        return self.disks[disk] / ".basaltwater/home/agent" / relative

    def write(self, relative, content="saved"):
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        return path

    def test_a_new_vm_downloads_straight_to_the_data_disk(self):
        output = self.place([["storage", "caches"]])
        self.write(BROWSERS + "/chromium-1/chrome")
        self.assertEqual((self.on_disk(BROWSERS) / "chromium-1/chrome").read_text(), "saved")
        self.assertFalse((self.home / CAPTURES).exists())
        self.assertEqual((self.home / ".cache").stat().st_mode & 0o777, 0o700)
        shared = self.disks["storage"] / "agent"
        self.assertEqual(shared.stat().st_mode & 0o777, 0o700)
        self.assertIn(f"{shared} is available to agent", output)
        unit = next(self.units.glob("*ms-playwright.mount")).read_text()
        self.assertIn(f"RequiresMountsFor={self.disks['storage']}\n", unit)
        self.assertIn("Options=bind\n", unit)

        self.commands.clear()
        self.assertEqual(self.place([["storage", "caches"]]), "")
        self.assertEqual(self.commands, [])

    def test_the_directory_for_large_files_belongs_to_the_login_user(self):
        shared = self.disks["storage"] / "agent"
        shared.mkdir()
        self.account.pw_uid += 1
        chown = steps.os.chown
        # An interrupted run can leave the new directory to root.
        self.assertIn(f"{shared} is available to agent", self.place([["storage", "caches"]]))
        chown.assert_any_call(str(shared), self.account.pw_uid, self.account.pw_gid, follow_symlinks=False)
        chown.reset_mock()
        (shared / "archive").write_text("kept by an administrator")
        self.assertIn(f"! {shared} belongs to another account", self.place([["storage", "caches"]]))
        self.assertNotIn(str(shared), [call.args[0] for call in chown.call_args_list])

        elsewhere = self.disks["second"]
        (shared / "archive").unlink()
        shared.rmdir()
        shared.symlink_to(elsewhere)
        self.assertNotIn(str(shared), self.place([["storage", "caches"]]))

    def test_existing_files_move_with_their_modes_and_links(self):
        module = self.write("go/pkg/mod/example/go.mod")
        os.link(module, module.with_name("linked"))
        module.parent.chmod(0o555)
        self.write(CAPTURES + "/run/result.json")
        self.place([["storage", "caches", "artifacts"]])
        moved = self.on_disk("go/pkg/mod/example/go.mod")
        self.assertTrue(moved.samefile(module))
        self.assertTrue(moved.samefile(moved.with_name("linked")))
        self.assertEqual(moved.parent.stat().st_mode & 0o777, 0o555)
        self.assertEqual((self.on_disk(CAPTURES) / "run/result.json").read_text(), "saved")
        self.assertEqual(list(self.home.rglob("*" + steps.WAITING)), [])
        moved.parent.chmod(0o755)

    def test_files_written_during_the_copy_are_kept(self):
        original = self.write(CAPTURES + "/first")

        def write_late(command):
            if "/usr/bin/mv" in command:
                original.with_name("late").write_text("late")
            return False

        self.fail_on = write_late
        self.place([["storage"]])
        self.assertEqual((self.on_disk(CAPTURES) / "late").read_text(), "late")

    def points(self):
        """Every command that a move depends on."""
        return {
            "copy": lambda command: "/usr/bin/rsync" in command,
            "rename": lambda command: "/usr/bin/mv" in command and command[-1].endswith(steps.WAITING),
            "mount": lambda command: command[:2] == ["systemctl", "enable"],
            "remove": lambda command: any("rm -rf" in part for part in command),
        }

    def test_an_interrupted_move_finishes_on_the_next_run(self):
        self.failure = KeyboardInterrupt
        for number, (point, fail_on) in enumerate(self.points().items()):
            with self.subTest(point=point):
                name = f"{number}-{point}"
                self.write(f"{CAPTURES}/{name}")
                self.fail_on = fail_on
                with self.assertRaises(KeyboardInterrupt):
                    self.place([["storage", "artifacts"]])
                self.fail_on = None
                self.write(f"{CAPTURES}/{name}-later")
                self.place([["storage", "artifacts"]])
                for saved in (name, name + "-later"):
                    self.assertEqual((self.on_disk(CAPTURES) / saved).read_text(), "saved")
                self.assertEqual(list(self.home.rglob("*" + steps.WAITING)), [])
                self.place([])

    def test_a_failed_move_keeps_the_files_usable_and_places_the_others(self):
        captured = self.write(CAPTURES + "/result")
        for point, fail_on in self.points().items():
            with self.subTest(point=point):
                self.fail_on = lambda command, fail_on=fail_on: fail_on(command) and "browser-tests" in " ".join(command)
                output = self.place([["storage", "artifacts"]])
                self.assertIn("  ! Could not", output)
                self.assertEqual(captured.read_text(), "saved")
                self.assertTrue((self.home / ".local/state/basaltwater/playwright-mcp").is_symlink())
                waiting = captured.parent.with_name(captured.parent.name + steps.WAITING)
                moved = point == "remove"
                self.assertEqual(captured.parent.is_symlink(), moved)
                self.assertEqual(waiting.exists(), moved)
                self.assertEqual(any(self.units.glob("*browser?tests.mount")), moved)
                if moved:
                    self.assertIn(f"Delete {waiting} as root", output)
        self.fail_on = None
        self.assertEqual(self.place([["storage", "artifacts"]]), "")
        self.assertFalse(waiting.exists())

    def test_directories_that_cannot_move_stay_on_the_root_disk(self):
        browser = self.write(BROWSERS + "/chrome")
        image = self.write(".local/share/containers/storage/image")
        (self.home / "elsewhere").mkdir()
        (self.home / ".npm").symlink_to(self.home / "elsewhere")
        self.busy.add(str(browser.parent))
        output = self.place([["storage", "caches"]])
        for text in ("ms-playwright on the root disk: it is in use", "podman system reset", ".npm in place"):
            self.assertIn(text, output)
        for path in (browser, image):
            self.assertFalse(path.parent.is_symlink())
            self.assertEqual(path.read_text(), "saved")
        self.assertTrue((self.home / "go/pkg").is_symlink())

        self.busy.clear()
        with patch.object(steps.os, "statvfs", return_value=SimpleNamespace(f_bavail=0, f_frsize=4096)):
            self.assertIn("do not fit", self.place([["storage", "caches"]]))
        # What 'podman system reset' leaves behind does not count as images.
        image.rename(image.with_name("storage.lock"))
        (image.parent / "overlay/l").mkdir(parents=True)
        (image.parent / "overlay/.has-mount-program").write_text("false")
        self.place([["storage", "caches"]])
        for relative, path in ((BROWSERS, browser.parent), (".local/share/containers", image.parent.parent)):
            self.assertTrue(self.on_disk(relative).samefile(path))

    def test_returning_to_the_root_disk_keeps_the_files(self):
        self.place([["storage"]])
        self.write(CAPTURES + "/result")
        self.stuck = True
        self.assertIn("it is in use", self.place([]))
        self.assertTrue((self.home / CAPTURES / "result").exists())
        self.stuck = False
        self.assertIn(f"remain in {self.on_disk(CAPTURES)}", self.place([]))
        self.assertEqual(list((self.home / CAPTURES).iterdir()), [])
        self.assertEqual((self.on_disk(CAPTURES) / "result").read_text(), "saved")
        self.assertEqual(list(self.units.iterdir()), [])
        self.assertEqual(self.place([]), "")

    def test_changing_disks_uses_the_new_disk(self):
        self.place([["storage", "artifacts"]])
        self.write(CAPTURES + "/old")
        self.place([["second", "artifacts"]])
        self.assertTrue(self.on_disk(CAPTURES, "second").samefile(self.home / CAPTURES))
        self.assertEqual((self.on_disk(CAPTURES) / "old").read_text(), "saved")

    def test_unsafe_targets_are_refused(self):
        source = self.on_disk(CAPTURES)
        source.parent.mkdir(parents=True)
        source.symlink_to(self.home)
        self.assertIn("does not belong", self.place([["storage"]]))
        self.assertFalse((self.home / CAPTURES).is_symlink())
        source.unlink()
        unit = self.units / (str(self.home / CAPTURES).strip("/").replace("/", "-") + ".mount")
        unit.write_text("[Mount]\nWhat=/elsewhere\n")
        self.assertIn("unmanaged mount", self.place([["storage"]]))
        self.assertEqual(unit.read_text(), "[Mount]\nWhat=/elsewhere\n")
        self.assertFalse((self.home / CAPTURES).is_symlink())

    def test_dry_run_changes_nothing(self):
        with patch.object(steps, "is_dry_run", return_value=True):
            self.assertIn(f"Would keep artifacts on {self.disks['storage']}", self.place([["storage"]]))
            self.assertIn("on the root disk", self.place([]))
        self.assertEqual(self.commands, [])
        self.assertEqual(list(self.disks["storage"].iterdir()), [])


if __name__ == "__main__":
    unittest.main()

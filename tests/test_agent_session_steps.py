from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import basaltwater
from common import agent_session_steps as steps
from lib.arg_parser import create_setup_argument_parser
from lib.config import SetupConfig
from lib.system_types import get_steps_for_system_type
from lib.t3code_logs import repeated_sleep_denials


class AgentSessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.policy = self.root / "t3code/policy.json"
        self.enterContext(patch.object(steps, "_POLICY_DIR", self.policy.parent))
        self.enterContext(patch("lib.t3code_logs._POLICY_DIR", str(self.policy.parent)))
        self.enterContext(patch.object(steps, "is_dry_run", return_value=False))
        self.enterContext(patch.object(steps.pwd, "getpwnam", return_value=SimpleNamespace(
            pw_dir=str(self.root), pw_uid=1234,
        )))
        self.run = self.enterContext(patch.object(steps, "run"))
        self.run.return_value = SimpleNamespace(returncode=0, stdout='s "ignore"\n')
        self.missing = self.enterContext(patch.object(steps, "missing_packages"))
        self.missing.return_value = ["gnome-keyring", "libpam-gnome-keyring"]
        self.config = SetupConfig(host="192.0.2.4", username="operator", machine_type="vm",
                                  system_type="agent_code_vm", agent_tools=["antigravity"],
                                  web_interfaces=["t3code"], antigravity_keyring=True)

    def test_plan_order_and_selection(self) -> None:
        def plan(config):
            return [step.__name__ for _, step in get_steps_for_system_type(config)]

        names = plan(self.config)
        self.assertLess(names.index("configure_secret_service"), names.index("install_antigravity"))
        self.assertLess(names.index("install_t3code_web"), names.index("configure_t3_power"))
        self.config.antigravity_keyring = False
        self.assertNotIn("configure_secret_service", plan(self.config))
        self.assertIn("install_antigravity", plan(self.config))
        steps.configure_secret_service(self.config)
        self.missing.assert_not_called()
        self.run.assert_not_called()
        self.config.install_antigravity = False
        self.config.web_interfaces = []
        self.assertNotIn("configure_t3_power", plan(self.config))
        self.assertNotIn("configure_secret_service", plan(self.config))
        self.config.disable_web_interface = True
        self.assertIn("configure_t3_power", plan(self.config))

    def test_keyring_is_opt_in_across_setup_remote_and_replay(self) -> None:
        def config(*flags, remote=False):
            parser = create_setup_argument_parser("test", for_remote=remote)
            args = parser.parse_args(list(flags) if remote else ["example.test", "operator", *flags])
            if remote:
                args.host = "localhost"
            return SetupConfig.from_args(args, "agent_code_vm")

        for enabled in (False, True):
            initial = config("--antigravity", *(["--antigravity-keyring"] if enabled else []))
            saved = initial.to_dict()
            self.assertIs(saved["antigravity_keyring"], enabled)
            if not enabled:
                del saved["antigravity_keyring"]  # legacy setup
            restored = SetupConfig.from_dict(initial.host, initial.system_type, saved)
            remote = config(*shlex.split(" ".join(restored.to_remote_args())), remote=True)
            replay = config(*shlex.split(" ".join(restored.to_setup_command()))[5:])
            for current in (initial, restored, remote, replay):
                current.validate_agent_provider_selection()
                plan = [step for _, step in get_steps_for_system_type(current)]
                self.assertEqual(steps.configure_secret_service in plan, enabled)

    def test_patch_can_enable_preserve_and_revoke_without_reselecting_providers(self) -> None:
        parser, _, _ = basaltwater.create_basaltwater_parser(_command="patch")
        current = self.config
        current.antigravity_keyring = False
        for flags, enabled in ((["--antigravity-keyring"], True), ([], True),
                               (["--no-antigravity-keyring"], False)):
            args = parser.parse_args(["patch", "example.test", "operator", *flags])
            with patch("basaltwater.load_setup_command", return_value=current), \
                    patch("basaltwater._execute_patch_config", return_value=0) as execute:
                self.assertEqual(basaltwater.run_patch_command(args), 0)
            current = execute.call_args.args[0]
            self.assertTrue(current.install_antigravity)
            self.assertIs(current.antigravity_keyring, enabled)

    def test_opt_in_requires_supported_provider_desktop_and_boolean(self) -> None:
        for profile, tools, option in (("agent_vm", ["antigravity"], True),
                                       ("agent_workstation", ["claude"], True),
                                       ("server_wsl", ["antigravity"], True),
                                       ("agent_code_vm", ["antigravity"], "false")):
            with self.subTest(profile=profile), self.assertRaisesRegex(ValueError, "antigravity[-_]keyring"):
                SetupConfig(host="example.test", username="operator", system_type=profile,
                            agent_tools=tools, antigravity_keyring=option).validate_agent_provider_selection()

    def test_provider_changes_clear_stale_keyring_and_allow_reselection(self) -> None:
        parser, _, _ = basaltwater.create_basaltwater_parser(_command="patch")

        def change(current, *flags, invalid=False):
            args = parser.parse_args(["patch", "example.test", "operator", *flags])
            with patch("basaltwater.load_setup_command", return_value=current), \
                    patch("basaltwater._execute_patch_config", return_value=0) as execute:
                self.assertEqual(basaltwater.run_patch_command(args), int(invalid))
            if invalid:
                execute.assert_not_called()
                return
            updated = execute.call_args.args[0]
            return SetupConfig.from_dict(updated.host, updated.system_type, updated.to_dict())

        change(self.config, "--claude", "--antigravity-keyring", invalid=True)
        change(self.config, "--no-agent-tool", "antigravity", "--claude", "--antigravity-keyring", invalid=True)
        change(self.config, "--no-agent-tool", "antigravity", invalid=True)
        switched = change(self.config, "--claude")
        self.assertFalse(switched.antigravity_keyring)
        self.assertEqual(switched.selected_agent_tools(), ["gh", "claude"])
        both = change(self.config, "--claude", "--antigravity", "--no-gh")
        self.assertTrue(both.antigravity_keyring)
        remaining = change(both, "--no-agent-tool", "antigravity")
        self.assertEqual(remaining.selected_agent_tools(), ["claude"])
        self.assertFalse(remaining.antigravity_keyring)
        restored = change(remaining, "--claude", "--antigravity")
        self.assertEqual(restored.selected_agent_tools(), ["claude", "antigravity"])
        self.assertFalse(restored.antigravity_keyring)
        self.assertEqual(restored.agent_tools_removed, ["gh"])
        self.assertTrue(change(restored, "--no-agent-tool", "claude").install_antigravity)

    def test_dry_run_does_not_probe_or_write(self) -> None:
        self.config.dry_run = True
        steps.configure_t3_power(self.config)
        steps.configure_secret_service(self.config)
        self.run.assert_not_called()
        self.missing.assert_not_called()
        self.assertFalse(self.policy.parent.exists())

    def test_policy_is_checked_before_publication_and_reconciles_on_vm_change(self) -> None:
        def check(command, **kwargs):
            if command[0] == "busctl":
                return SimpleNamespace(returncode=0, stdout='s "ignore"\n')
            self.assertEqual(command[:4], ["runuser", "-u", "operator", "--"])
            self.assertEqual(command[-3:-1], ["policy", "check"])
            self.assertFalse(self.policy.exists())
            self.assertEqual(Path(command[-1]).read_bytes(), steps._POWER_POLICY)
            return SimpleNamespace(returncode=0)

        self.run.side_effect = check
        steps.configure_t3_power(self.config)
        self.assertEqual(json.loads(self.policy.read_bytes())["settings"], {
            "keepAwakeWhileAgentsWork": {"value": False, "locked": False},
        })
        self.assertEqual(self.policy.stat().st_mode & 0o777, 0o644)
        first = self.policy.stat()
        steps.configure_t3_power(self.config)
        self.assertEqual(first.st_ino, self.policy.stat().st_ino)
        self.run.side_effect = TimeoutError()
        steps.configure_t3_power(self.config)
        self.assertTrue(self.policy.exists())
        self.run.side_effect = None
        self.run.return_value.stdout = 's "incomplete'
        steps.configure_t3_power(self.config)
        self.assertTrue(self.policy.exists())
        self.run.return_value.stdout = 's "suspend"'
        steps.configure_t3_power(self.config)
        self.assertFalse(self.policy.exists())
        steps.configure_t3_power(self.config)
        self.assertFalse(self.policy.exists())

    def test_hardware_containers_and_removal(self) -> None:
        self.config.machine_type = "hardware"
        steps.configure_t3_power(self.config)
        self.run.assert_not_called()
        for machine in ("privileged", "unprivileged"):
            self.config.machine_type = machine
            self.config.disable_web_interface = False
            steps.configure_t3_power(self.config)
            self.assertTrue(self.policy.exists())
            self.config.disable_web_interface = True
            steps.configure_t3_power(self.config)
            self.assertFalse(self.policy.exists())
        self.assertEqual(self.run.call_count, 2)

    def test_unavailable_policy_support_preserves_native_defaults(self) -> None:
        self.config.machine_type = "unprivileged"
        self.run.return_value.returncode = 1
        steps.configure_t3_power(self.config)
        self.assertEqual(list(self.policy.parent.iterdir()), [])
        self.run.side_effect = TimeoutError()
        steps.configure_t3_power(self.config)
        self.assertFalse(self.policy.exists())

    def test_operator_policy_and_links_are_preserved(self) -> None:
        self.policy.parent.mkdir()
        self.policy.parent.chmod(0o755)
        for content in (b"{}", steps._POWER_POLICY + b"\n", b"malformed"):
            self.policy.write_bytes(content)
            for machine in ("unprivileged", "hardware"):
                self.config.machine_type = machine
                steps.configure_t3_power(self.config)
                self.assertEqual(self.policy.read_bytes(), content)
        self.policy.unlink()
        other = self.root / "administrator.json"
        other.write_bytes(steps._POWER_POLICY)
        self.policy.symlink_to(other)
        steps.configure_t3_power(self.config)
        self.assertTrue(self.policy.is_symlink())
        self.run.assert_not_called()

    def test_preserves_nonstandard_directory_and_concurrent_policy(self) -> None:
        other = self.root / "operator"
        other.mkdir()
        self.policy.parent.symlink_to(other)
        for machine in ("hardware", "unprivileged"):
            self.config.machine_type = machine
            steps.configure_t3_power(self.config)
        self.run.assert_not_called()
        self.assertEqual(list(other.iterdir()), [])
        self.policy.parent.unlink()

        def publish_during_check(*args, **kwargs):
            self.policy.write_text("{}")
            return SimpleNamespace(returncode=0)

        self.run.side_effect = publish_during_check
        steps.configure_t3_power(self.config)
        self.assertEqual(self.policy.read_text(), "{}")
        self.assertEqual(list(self.policy.parent.iterdir()), [self.policy])

    def test_desktop_installs_only_missing_packages_and_never_starts_login(self) -> None:
        with patch.object(steps, "_secret_provider_present", return_value=False):
            steps.configure_secret_service(self.config)
            self.missing.return_value = []
            steps.configure_secret_service(self.config)
        self.run.assert_called_once()
        self.assertEqual(self.run.call_args.args[0], [
            "apt-get", "install", "-y", "-qq", "--no-remove", "--no-install-recommends",
            "gnome-keyring", "libpam-gnome-keyring",
        ])

    def test_session_provider_or_activation_file_avoids_second_provider(self) -> None:
        with patch.object(steps.os.path, "lexists", side_effect=lambda path: str(path).endswith("/bus")):
            self.run.return_value.stdout = "org.freedesktop.secrets  - - - (activatable)\n"
            steps.configure_secret_service(self.config)
        self.run.assert_called_once()
        command = self.run.call_args.args[0]
        self.assertIn("XDG_RUNTIME_DIR=/run/user/1234", command)
        self.assertEqual(command[-5:], ["busctl", "--user", "--no-legend", "--no-pager", "list"])
        activation = self.root / ".local/share/dbus-1/services/org.freedesktop.secrets.service"
        activation.parent.mkdir(parents=True)
        activation.touch()
        steps.configure_secret_service(self.config)
        self.run.assert_called_once()

    def test_new_account_without_bus_and_unreadable_running_bus_differ(self) -> None:
        with patch.object(steps.os.path, "lexists", return_value=False):
            steps.configure_secret_service(self.config)
            self.assertEqual(self.run.call_args.args[0][0], "apt-get")
        self.run.reset_mock()
        with patch.object(steps.os.path, "lexists", side_effect=lambda path: str(path).endswith("/bus")):
            self.run.side_effect = TimeoutError()
            steps.configure_secret_service(self.config)
            self.run.assert_called_once()
            self.assertIn("busctl", self.run.call_args.args[0])

    def test_headless_skips_keyring_and_rdp_repairs_login_support(self) -> None:
        self.config.system_type = "agent_vm"
        steps.configure_secret_service(self.config)
        self.missing.assert_not_called()
        self.config.enable_rdp = True
        self.missing.return_value = ["libpam-gnome-keyring"]
        steps.configure_secret_service(self.config)
        self.assertEqual(self.run.call_args.args[0][-1], "libpam-gnome-keyring")

    def test_only_explicit_safe_false_clears_historical_denials(self) -> None:
        data = self.root / ".t3/userdata"
        (data / "logs").mkdir(parents=True)
        (data / "logs/boot-service.log").write_text((
            "[12:00] WARN (#1): keep-awake sleep inhibitor stopped\n"
            "    cause: 'KeepAwakeInhibitorExited: Failed to inhibit: Access denied'\n"
        ) * 2)
        settings = data / "settings.json"
        self.assertTrue(repeated_sleep_denials(str(self.root)))
        key = '"keepAwakeWhileAgentsWork"'
        for value in ("true", "null", "0", '"false"', "false," + key + ":true", "invalid"):
            settings.write_text("{" + key + ":" + value + "}")
            self.assertTrue(repeated_sleep_denials(str(self.root)))
        settings.write_text("{" + key + ":false}")
        self.assertFalse(repeated_sleep_denials(str(self.root)))
        self.policy.parent.mkdir()
        self.policy.write_text('{"settings":{' + key + ':{"value":true,"locked":true}}}')
        self.assertTrue(repeated_sleep_denials(str(self.root)))
        self.policy.write_bytes(steps._POWER_POLICY)
        self.assertFalse(repeated_sleep_denials(str(self.root)))
        settings.rename(data / "other")
        settings.symlink_to(data / "other")
        self.assertTrue(repeated_sleep_denials(str(self.root)))
        settings.unlink()
        os.mkfifo(settings)
        self.assertTrue(repeated_sleep_denials(str(self.root)))

"""Configuration and delivery tests for outbound notification levels."""

from __future__ import annotations

import argparse
import io
import logging
import shlex
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from lib.arg_parser import add_setup_arguments
from lib.cache import merge_setup_configs
from lib.config import SetupConfig
from lib.notifications import (
    Notification,
    NotificationConfig,
    NotificationSender,
    load_notification_configs_from_state,
    parse_notification_args,
)
from lib.runtime_config import RuntimeConfig


def _setup_config(**overrides: object) -> SetupConfig:
    values: dict[str, object] = {
        "host": "server.example",
        "username": "admin",
        "system_type": "server_lite",
    }
    values.update(overrides)
    return SetupConfig(**values)


class TestNotificationLevelCli(unittest.TestCase):
    def setUp(self) -> None:
        self.parser = argparse.ArgumentParser()
        add_setup_arguments(self.parser)

    def test_level_is_optional_and_accepts_supported_value(self) -> None:
        omitted = self.parser.parse_args(["server.example"])
        selected = self.parser.parse_args(
            ["server.example", "--notification-level", "warning"]
        )

        self.assertIsNone(omitted.notification_level)
        self.assertEqual(selected.notification_level, "warning")
        self.assertIsNone(omitted.notification_strict_https)

    def test_strict_https_flag_supports_explicit_enable_and_disable(self) -> None:
        enabled = self.parser.parse_args(
            ["server.example", "--notification-strict-https"]
        )
        disabled = self.parser.parse_args(
            ["server.example", "--no-notification-strict-https"]
        )

        self.assertTrue(enabled.notification_strict_https)
        self.assertFalse(disabled.notification_strict_https)

    def test_invalid_level_is_rejected(self) -> None:
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.parser.parse_args(
                ["server.example", "--notification-level", "debug"]
            )


class TestNotificationLevelConfig(unittest.TestCase):
    def test_patch_pins_and_rotates_one_saved_panel_without_replacing_targets(self) -> None:
        import basaltwater

        parser, _, _ = basaltwater.create_basaltwater_parser(_command="patch")
        original = "https://panel.example:9443/api/v1/notifications#" + "x" * 43
        other = ["webhook", "http://other.example/events"]
        saved = _setup_config(notify_specs=[other, ["webhook", original]])
        for digest in ("a" * 64, "b" * 64):
            args = parser.parse_args(["patch", "server.example", "admin",
                                      "--notification-panel-ca-sha256", "PANEL.example", digest])
            before = saved.notify_specs[1][1]
            with patch.object(basaltwater, "load_setup_command", return_value=saved), \
                    patch.object(basaltwater, "_execute_patch_config", return_value=0) as execute:
                self.assertEqual(basaltwater.run_patch_command(args), 0)
            self.assertEqual(saved.notify_specs[1][1], before)
            saved = execute.call_args.args[0]
            self.assertEqual(saved.notify_specs, [other, ["webhook", original + ".ca-sha256=" + digest]])
            remote = argparse.ArgumentParser()
            add_setup_arguments(remote, for_remote=True)
            replay = remote.parse_args(shlex.split(" ".join(saved.to_remote_args())))
            self.assertEqual(replay.notify_specs, saved.notify_specs)

    def test_panel_patch_rejects_ambiguous_or_invalid_selection_without_disclosing_link(self) -> None:
        import basaltwater

        parser, _, _ = basaltwater.create_basaltwater_parser(_command="patch")
        token = "x" * 43
        link = ["webhook", "https://panel.example/api/v1/notifications#" + token]
        digest = "a" * 64
        for specs, value, extra in (
            ([link], "invalid", []), ([], digest, []), ([link, link], digest, []),
            ([["webhook", "https://panel.example/other#" + token]], digest, []),
            ([link], digest, ["--notify", "mailbox", "ops@example.com"]),
        ):
            args = parser.parse_args(["patch", "server.example", "admin",
                                      "--notification-panel-ca-sha256", "panel.example", value, *extra])
            with patch.object(basaltwater, "load_setup_command", return_value=_setup_config(notify_specs=specs)), \
                    patch.object(basaltwater, "_execute_patch_config") as execute, redirect_stdout(io.StringIO()) as output:
                self.assertEqual(basaltwater.run_patch_command(args), 1)
                execute.assert_not_called()
                self.assertNotIn(token, output.getvalue())

    def test_ca_file_round_trips_across_patch_remote_setup_and_runtime(self) -> None:
        ca_file = "/etc/basaltwater/private CA.pem"
        config = _setup_config(notification_ca_file=ca_file)
        parser = argparse.ArgumentParser()
        add_setup_arguments(parser, for_remote=True)
        parsed = parser.parse_args(shlex.split(" ".join(config.to_remote_args())))
        self.assertEqual(parsed.notification_ca_file, ca_file)
        self.assertIn(f"--notification-ca-file {shlex.quote(ca_file)}", config.to_setup_command())
        saved = config.to_dict()
        restored = SetupConfig.from_dict(config.host, config.system_type, saved)
        self.assertEqual(restored.notification_ca_file, ca_file)
        self.assertIsNone(restored.notification_strict_https)
        self.assertEqual(RuntimeConfig.from_dict(saved).notification_ca_file, ca_file)
        self.assertTrue(RuntimeConfig.from_dict(saved).notification_strict_https)
        self.assertTrue(RuntimeConfig.from_setup_config(restored).notification_strict_https)
        self.assertEqual(merge_setup_configs(restored, _setup_config()).notification_ca_file, ca_file)
        cleared = merge_setup_configs(
            restored, _setup_config(notification_ca_file="", notification_strict_https=False),
        )
        self.assertFalse(cleared.notification_strict_https)
        self.assertFalse(RuntimeConfig.from_dict(cleared.to_dict()).notification_strict_https)
        parsed = parser.parse_args(shlex.split(" ".join(cleared.to_remote_args())))
        self.assertFalse(parsed.notification_strict_https)
        self.assertEqual(parsed.notification_ca_file, "")

    def test_ca_file_rejects_relative_paths_and_unverified_https(self) -> None:
        with self.assertRaisesRegex(ValueError, "absolute path"):
            _setup_config(notification_ca_file="relative.pem")
        with self.assertRaisesRegex(ValueError, "require verified HTTPS"):
            _setup_config(notification_ca_file="/fixture/ca.pem", notification_strict_https=False)

    def test_level_round_trips_through_setup_state_and_commands(self) -> None:
        config = _setup_config(
            notification_level="warning",
            notification_strict_https=True,
        )

        self.assertIn("--notification-level warning", config.to_remote_args())
        self.assertIn("--notification-level warning", config.to_setup_command())
        self.assertIn("--notification-strict-https", config.to_remote_args())
        self.assertIn("--notification-strict-https", config.to_setup_command())
        self.assertEqual(config.to_dict()["notification_level"], "warning")
        self.assertTrue(config.to_dict()["notification_strict_https"])

        restored = SetupConfig.from_dict(
            config.host,
            config.system_type,
            dict(config.to_dict()),
        )
        self.assertEqual(restored.notification_level, "warning")
        self.assertTrue(restored.notification_strict_https)

    def test_patch_omission_preserves_level_and_explicit_value_changes_it(self) -> None:
        cached = _setup_config(
            notification_level="warning",
            notification_strict_https=True,
        )

        preserved = merge_setup_configs(cached, _setup_config())
        changed = merge_setup_configs(
            cached,
            _setup_config(
                notification_level="error",
                notification_strict_https=False,
            ),
        )

        self.assertEqual(preserved.notification_level, "warning")
        self.assertEqual(changed.notification_level, "error")
        self.assertTrue(preserved.notification_strict_https)
        self.assertFalse(changed.notification_strict_https)

    def test_invalid_programmatic_level_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "Notification level must be"):
            _setup_config(notification_level="debug")

    def test_runtime_config_keeps_saved_level(self) -> None:
        runtime = RuntimeConfig.from_setup_config(
            _setup_config(notification_level="off")
        )

        self.assertEqual(runtime.notification_level, "off")
        self.assertEqual(runtime.to_dict()["notification_level"], "off")

    def test_runtime_config_keeps_saved_strict_https_setting(self) -> None:
        runtime = RuntimeConfig.from_setup_config(
            _setup_config(notification_strict_https=True)
        )

        self.assertTrue(runtime.notification_strict_https)
        self.assertTrue(runtime.to_dict()["notification_strict_https"])

    def test_omitted_verification_setting_uses_default_after_state_round_trip(self) -> None:
        config = _setup_config()
        saved = config.to_dict()
        restored = SetupConfig.from_dict(config.host, config.system_type, saved)
        self.assertIsNone(restored.notification_strict_https)
        self.assertNotIn("--notification-strict-https", restored.to_remote_args())
        self.assertIsNone(RuntimeConfig.from_dict(saved).notification_strict_https)
        self.assertIsNone(RuntimeConfig.from_setup_config(restored).notification_strict_https)


class TestNotificationLevelDelivery(unittest.TestCase):
    def test_delivery_matrix(self) -> None:
        cases = (
            ("normal", "always", "good", "success", True),
            ("normal", "signal", "good", "success", False),
            ("verbose", "signal", "good", "success", True),
            ("warning", "always", "good", "success", False),
            ("warning", "always", "warning", "firing", True),
            ("warning", "always", "info", "resolved", True),
            ("error", "always", "warning", "firing", False),
            ("error", "always", "error", "firing", True),
            ("error", "always", "info", "resolved", True),
            ("off", "always", "error", "firing", False),
        )

        for level, policy, status, state, expected in cases:
            with self.subTest(
                level=level,
                policy=policy,
                status=status,
                state=state,
            ):
                sender = NotificationSender(
                    [
                        NotificationConfig(
                            type="webhook",
                            target="https://example.com/hook",
                            level=level,
                        )
                    ]
                )
                notification = Notification(
                    subject="Test",
                    job="test",
                    status=status,
                    message="Test event",
                    state=state,
                    delivery_policy=policy,
                )
                with patch.object(sender, "_send_webhook") as send_webhook:
                    self.assertTrue(sender.send(notification))

                self.assertEqual(send_webhook.called, expected)

    def test_parser_applies_one_level_to_every_target(self) -> None:
        configs = parse_notification_args(
            [
                ["webhook", "https://example.com/hook"],
                ["mailbox", "ops@example.com"],
            ],
            notification_level="verbose",
        )

        self.assertEqual([config.level for config in configs], ["verbose", "verbose"])

    def test_suppression_diagnostic_is_quiet_at_info_level(self) -> None:
        stream = io.StringIO()
        logger = logging.getLogger("test.notification-level.suppression")
        logger.handlers = []
        logger.propagate = False
        logger.addHandler(logging.StreamHandler(stream))
        logger.setLevel(logging.INFO)
        sender = NotificationSender(
            [
                NotificationConfig(
                    type="webhook",
                    target="https://example.com/hook",
                    level="warning",
                )
            ],
            logger=logger,
        )

        self.assertTrue(
            sender.send(
                Notification(
                    subject="Routine success",
                    job="test",
                    status="good",
                    message="Nothing requires attention",
                )
            )
        )
        self.assertNotIn("Notification suppressed", stream.getvalue())

    @patch(
        "lib.machine_state.load_notification_state",
        return_value={
            "notify_specs": [["mailbox", "ops@example.com"]],
            "notification_level": "warning",
        },
    )
    def test_saved_level_is_loaded_for_scheduled_jobs(self, _load_state) -> None:
        configs = load_notification_configs_from_state()

        self.assertEqual(len(configs), 1)
        self.assertEqual(configs[0].level, "warning")

    @patch(
        "lib.machine_state.load_notification_state",
        return_value={
            "notify_specs": [["mailbox", "ops@example.com"]],
            "notification_level": "corrupt",
        },
    )
    def test_corrupt_saved_level_falls_back_to_normal(self, _load_state) -> None:
        stream = io.StringIO()
        logger = logging.getLogger("test.notification-level.invalid-state")
        logger.handlers = []
        logger.propagate = False
        logger.addHandler(logging.StreamHandler(stream))
        logger.setLevel(logging.INFO)

        configs = load_notification_configs_from_state(logger)

        self.assertEqual(configs[0].level, "normal")
        self.assertIn("Invalid saved notification level", stream.getvalue())


if __name__ == "__main__":
    unittest.main()

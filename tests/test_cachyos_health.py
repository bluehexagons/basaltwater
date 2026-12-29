"""Selection, privacy, and host-health observations without real host probes."""

from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
import os
import stat
import tempfile
import unittest
from unittest.mock import patch

from common import cachyos_reboot as reboot
from lib import cachyos_doctor as doctor
from lib import cachyos_health as health
from lib.config import SetupConfig


class HealthTests(unittest.TestCase):
    def setUp(self):
        self.restart = self.enterContext(patch.object(
            reboot, "collect_reboot_notice", return_value=reboot.RebootNotice((), (), True),
        ))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(health, "SYNC_DATABASES", self.root / "sync"))
        self.enterContext(patch.object(health, "WEEKLY_CLEANUP", self.root / "cleanup"))
        self.enterContext(patch.object(health, "SYSTEM_UNITS", self.root / "units"))

    def test_leftover_one_off_units_are_not_reported_as_broken_services(self):
        transient = ("  run-p123-i456.scope loaded failed failed private-command\n"
                     "* run-r0a1b2c.service loaded failed failed private-command\n"
                     "\u25cf run-u7.service loaded failed failed private-command\n")
        self.assertEqual(health._failed_units("", "system"), ("available", "No failed units."))
        for scope, advice in (("user", "systemctl --user reset-failed"), ("system", "sudo systemctl reset-failed")):
            state, reason = health._failed_units(transient, scope)
            self.assertEqual(state, "deferred")
            self.assertIn("3 one-off systemd-run commands", reason)
            self.assertIn(advice, reason)
            self.assertNotIn("private", reason)
        state, reason = health._failed_units(
            transient + "* run-media-example.mount loaded failed failed private\n"
            "example.service loaded failed failed private\n", "system")
        self.assertEqual(state, "failed")
        self.assertIn("2 failed units", reason)
        self.assertIn("3 one-off", reason)
        self.assertNotIn("reset-failed", reason)

    def test_update_observation_dates_local_sync_metadata(self):
        self.assertEqual(health._sync_age(), "")
        health.SYNC_DATABASES.mkdir()
        self.assertEqual(health._sync_age(), "")
        database = health.SYNC_DATABASES / "example.db"
        database.write_text("fixture")
        os.utime(database, (1, 1))  # The mirror's timestamp is not the local refresh time.
        changed = database.lstat().st_ctime
        for days, text in ((0, ", last changed today"), (3, ", last changed 3 days ago"), (-2, "")):
            with patch.object(health.time, "time", return_value=changed + days * 86400 + 60):
                self.assertEqual(health._sync_age(), text)

    def test_pending_package_configuration_is_counted_without_paths(self):
        mirrors = "/etc/pacman.d/mirrorlist.pacnew\n"
        for response, state, text in (
            (("ok", ""), "available", "No package configuration files need review."),
            (("ok", mirrors), "available", "1 mirror list copies need no merge"),
            (("ok", mirrors + "/etc/private.conf.pacnew\n"), "deferred", "1 package configuration files need review"),
            (("ok", "error: private\n" + mirrors), "deferred", "not checked"),
            (("error", ""), "deferred", "not checked"),
            (("missing", ""), "deferred", "install pacman-contrib"),
            (("ok", "/etc/pacman.conf.pacnew\n"), "deferred", "keep your CachyOS repositories"),
        ):
            with self.subTest(response=response):
                [(name, observed, reason)] = health.collect_package_config_health(lambda *_: response, 1000)
                self.assertEqual((name, observed), ("health.package-configs", state))
                self.assertIn(text, reason)
                self.assertNotIn("private", reason)
                if "/etc/pacman.conf.pacnew" not in response[1]:
                    self.assertNotIn("Merge pacman.conf", reason)

    def test_weekly_cleanup_reports_failure_missing_timer_and_outdated_policy(self):
        self.assertEqual(health.collect_weekly_cleanup_health(lambda *_: self.fail("not installed"), 1000), [])
        source = Path(health.__file__).resolve().parent.parent
        modules = ("common/cachyos_cleanup.py", "common/service_tools/cachyos_weekly_maintenance.py",
                   "lib/agent/lifespans.py", "lib/maintenance_defaults.py")
        for module in modules:
            target = health.WEEKLY_CLEANUP / module
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((source / module).read_bytes())
        health.SYSTEM_UNITS.mkdir()
        units_source = source / health.WEEKLY_CLEANUP_SOURCE
        unit_files = [health.SYSTEM_UNITS / f"basaltwater-cachyos-cleanup@.{kind}" for kind in ("service", "timer")]
        for unit_file in unit_files:
            unit_file.write_bytes((units_source / unit_file.name).read_bytes())
        (health.WEEKLY_CLEANUP / ".managed").touch()
        service = {"ActiveState": "inactive", "Result": "success"}
        timer = {"ActiveState": "active", "UnitFileState": "enabled"}
        units = []

        def collect(**changes):
            def probe(command, uid):
                units.append(command[2])
                kind = command[2].rpartition(".")[2]
                values = {"service": service, "timer": timer}[kind] | changes.get(kind, {})
                return "ok", "".join(f"{key}={value}\n" for key, value in values.items())

            [(name, state, reason)] = health.collect_weekly_cleanup_health(probe, 1000)
            self.assertEqual(name, "maintenance.weekly-cleanup")
            self.assertNotIn("alice", reason)
            self.assertNotIn(str(self.root), reason)
            return state, reason

        with patch.object(health.pwd, "getpwuid", return_value=SimpleNamespace(pw_name="alice")):
            self.assertEqual(collect()[0], "available")
            self.assertEqual(units, ["basaltwater-cachyos-cleanup@alice.service",
                                     "basaltwater-cachyos-cleanup@alice.timer"])
            self.assertEqual(collect(service={"ActiveState": "failed", "Result": "exit-code"})[0], "failed")
            for change in ({"ActiveState": "inactive"}, {"UnitFileState": "disabled"}):
                state, reason = collect(timer=change)
                self.assertEqual(state, "deferred")
                self.assertIn("not active and enabled", reason)
            self.assertIn("could not be inspected", collect(timer={"private": "value"})[1])
            # Any installed helper, unit or removed module makes the copy outdated.
            removed = health.WEEKLY_CLEANUP / "lib/removed_example.py"
            for path in (health.WEEKLY_CLEANUP / modules[0], health.WEEKLY_CLEANUP / modules[-1], *unit_files, removed):
                original = path.read_bytes() if path.exists() else None
                path.write_text("previous version")
                with self.subTest(path=path.name):
                    state, reason = collect()
                    self.assertEqual(state, "deferred")
                    self.assertTrue(reason.endswith("sudo /usr/bin/bash scripts/cachyos-cleanup/install.sh"))
                if original is None:
                    path.unlink()
                else:
                    path.write_bytes(original)
            self.assertIsNone(health.weekly_cleanup_installer(source))
            unit_files[0].unlink()
            installer = str(source / "scripts/cachyos-cleanup/install.sh")
            self.assertTrue(Path(installer).is_file())
            self.assertEqual(health.weekly_cleanup_installer(source), ["sudo", "/usr/bin/bash", installer])
            (health.WEEKLY_CLEANUP / ".compact-packages").touch()
            self.assertEqual(health.weekly_cleanup_installer(source),
                             ["sudo", "/usr/bin/bash", installer, "--compact-packages"])
            self.assertTrue(collect()[1].endswith("install.sh --compact-packages"))
            for response, expected in ((("ok", "UnitFileState=enabled\n"), True), (("error", ""), False),
                                       (("ok", "UnitFileState=disabled\n"), False)):
                self.assertIs(health.weekly_cleanup_enabled(lambda *_: response, 1000), expected)
            (health.WEEKLY_CLEANUP / ".managed").unlink()
            self.assertFalse(health.weekly_cleanup_enabled(lambda *_: self.fail("not installed"), 1000))
            (health.WEEKLY_CLEANUP / ".managed").touch()
        with patch.object(health.pwd, "getpwuid", side_effect=KeyError):
            self.assertEqual(health.collect_weekly_cleanup_health(
                lambda *_: self.fail("no account"), 1000)[0][1], "deferred")

    def test_restart_advice_includes_partial_evidence_without_failing_setup(self):
        reason = "glibc was installed or updated after this boot"
        for reasons, unknown, state, message in (
            ((), (), "available", "No kernel/core-package restart signal"),
            ((), ("unavailable",), "deferred", "unknown"),
            ((reason,), (), "deferred", reason),
            ((reason,), ("unavailable",), "deferred", reason),
        ):
            self.restart.return_value = reboot.RebootNotice(reasons, unknown, True)
            with self.subTest(reasons=reasons, unknown=unknown), \
                    patch.object(health.shutil, "disk_usage", side_effect=PermissionError), \
                    patch.object(Path, "is_dir", return_value=True):
                result = {key: (status, detail) for key, status, detail in
                          health.collect_host_health(lambda *_: ("error", ""), 1000)}
                self.assertEqual(result["health.kernel"][0], "available")
                status, detail = result["health.restart"]
                self.assertEqual(status, state)
                self.assertIn(message, detail)
                if reasons and unknown:
                    self.assertIn("incomplete", detail)

    def test_ssh_policy_and_bootstrap_deadline_are_observed_without_activation(self):
        def collect(*, enabled=True, main=None, window=None):
            calls = []

            def probe(command, uid):
                calls.append(command)
                values = window if "bootstrap" in command[2] else main
                return "ok", "\n".join(key + "=" + value for key, value in values.items()) + "\n"

            result = {name: (state, reason) for name, state, reason in
                      health.collect_ssh_health(probe, 1000, enabled=enabled)}
            self.assertTrue(all(command[:2] == ["/usr/bin/systemctl", "show"] for command in calls))
            self.assertNotIn("private-value", str(result))
            return result

        main = {"LoadState": "loaded", "ActiveState": "active", "UnitFileState": "enabled"}
        window = {"LoadState": "loaded", "ActiveState": "active", "RuntimeMaxUSec": "15min",
                  "Transient": "yes", "KillMode": "control-group", "Restart": "no"}
        result = collect(main=main, window=window)
        self.assertEqual(result["service.ssh"][0], "available")
        self.assertIn("not verified", result["service.ssh"][1])
        self.assertEqual(result["security.ssh-bootstrap"][0], "deferred")
        for changes in ({"RuntimeMaxUSec": "infinity"}, {"RuntimeMaxUSec": "61min"},
                        {"RuntimeMaxUSec": "1" * 5000 + "s"},
                        {"Transient": "no"}, {"Restart": "always"}, {"KillMode": "process"}):
            self.assertEqual(collect(main=main, window=window | changes)["security.ssh-bootstrap"][0], "failed")
        self.assertEqual(collect(enabled=False, main=main, window=window)["security.ssh-bootstrap"][0], "failed")
        self.assertEqual(collect(main=main | {"UnitFileState": "disabled"}, window=window)["service.ssh"][0], "failed")
        closed = window | {"LoadState": "not-found", "ActiveState": "inactive"}
        stopped = main | {"LoadState": "not-found", "ActiveState": "inactive", "UnitFileState": ""}
        result = collect(enabled=False, main=stopped, window=closed)
        self.assertTrue(all(state == "available" for state, _ in result.values()))
        for bad in ({"private": "private-value"}, main | {"private": "private-value"}):
            self.assertEqual(collect(main=bad, window=bad)["service.ssh"][0], "deferred")

    def test_sunshine_failed_service_is_reported_without_launching_it(self):
        calls = []

        def probe(command, uid):
            calls.append(command)
            return "ok", "ActiveState=failed\nResult=core-dump\nprivate=not-published\n"

        with patch.object(health.shutil, "which", return_value=None):
            # Unexpected fields cannot be interpreted as successful observations.
            result = health.collect_sunshine_health(probe, 1000, bus_ready=True)
            self.assertEqual(result[0][1], "deferred")
            result = health.collect_sunshine_health(
                lambda *_: ("ok", "ActiveState=failed\nResult=core-dump\n"), 1000, bus_ready=True)
            self.assertEqual(result[0][1], "failed")
            self.assertEqual(result[2][1], "deferred")
        self.assertEqual(calls[0], ["/usr/bin/systemctl", "--user", "show",
                                   "app-dev.lizardbyte.app.Sunshine.service",
                                   "--property=ActiveState", "--property=Result"])
        self.assertNotIn("not-published", str(result))

    def test_sunshine_inactive_or_unknown_is_expected_without_bus_activation(self):
        with patch.object(health.shutil, "which", return_value=None):
            for status, output in (("ok", "ActiveState=inactive\nResult=success\n"), ("error", "private")):
                result = health.collect_sunshine_health(lambda *_: (status, output), 1000, bus_ready=True)
                self.assertEqual(result[0][1], "deferred")
            with patch("lib.cachyos_doctor._probe") as probe:
                health.collect_sunshine_health(probe, 1000, bus_ready=False)
                probe.assert_not_called()

    def test_vaapi_encoding_profile_is_observed_without_live_encoding(self):
        node = Path("/dev/dri/renderD128")
        calls = []

        def probe(command, uid):
            calls.append(command)
            if "vainfo" in command[0]:
                return "ok", "VAProfileH264High : VAEntrypointEncSliceLP\nprivate driver text\n"
            if "--property=UnitFileState" in command:
                return "ok", "UnitFileState=enabled\n"
            return "ok", "ActiveState=active\nResult=success\n"

        with patch.object(health.shutil, "which", return_value="/usr/bin/vainfo"), \
                patch.object(Path, "glob", return_value=[node]), \
                patch.object(Path, "lstat", return_value=SimpleNamespace(st_mode=stat.S_IFCHR | 0o660)):
            result = health.collect_sunshine_health(probe, 1000, bus_ready=True)
        self.assertEqual([state for _, state, _ in result], ["available", "available", "available"])
        self.assertIn(["/usr/bin/vainfo", "--display", "drm", "--device", str(node)], calls)
        self.assertNotIn("private driver", str(result))
        self.assertNotIn(str(node), str(result))

    def test_vaapi_decode_only_errors_and_symlinks_never_establish_encoding(self):
        node = Path("/dev/dri/renderD128")
        with patch.object(health.shutil, "which", return_value="/usr/bin/vainfo"), \
                patch.object(Path, "glob", return_value=[node]):
            for mode, output in ((stat.S_IFCHR, "VAProfileH264High : VAEntrypointVLD\n"),
                                 (stat.S_IFLNK, "VAProfileH264High : VAEntrypointEncSlice\n")):
                with patch.object(Path, "lstat", return_value=SimpleNamespace(st_mode=mode)):
                    result = health.collect_sunshine_health(lambda *_: ("ok", output), 1000, bus_ready=False)
                    self.assertEqual(result[2][1], "deferred")

    def test_sunshine_login_enablement_is_separate_from_session_activity(self):
        cases = [("enabled", "available"), ("disabled", "failed"), ("masked", "failed"),
                 ("enabled-runtime", "failed"), ("", "deferred"), ("private-secret", "deferred")]
        with patch.object(health.shutil, "which", return_value=None):
            for value, expected in cases:
                def probe(command, uid):
                    return ("ok", f"UnitFileState={value}\n") if "--property=UnitFileState" in command else (
                        "ok", "ActiveState=inactive\nResult=success\n")
                result = {name: (state, reason) for name, state, reason in
                          health.collect_sunshine_health(probe, 1000, bus_ready=True)}
                self.assertEqual(result["service.sunshine"][0], "deferred")
                self.assertEqual(result["startup.sunshine"][0], expected)
                self.assertNotIn("private-secret", str(result))

    def test_duplicate_sunshine_properties_cannot_establish_service_health(self):
        with patch.object(health.shutil, "which", return_value=None):
            result = health.collect_sunshine_health(lambda *_: (
                "ok", "ActiveState=failed\nActiveState=active\nResult=success\n"), 1000, bus_ready=True)
        self.assertEqual(result[0][1], "deferred")

    def test_t3_permissions_are_checked_without_reading_credentials(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            self.assertEqual(health.collect_t3_storage_health(home, os.getuid())[0][1], "deferred")
            root = home / ".t3"
            root.mkdir(mode=0o700)
            userdata = root / "userdata"
            userdata.mkdir(mode=0o700)
            token = userdata / "clerk-tokens.json"
            with patch.object(Path, "read_text", side_effect=AssertionError("Must not open data")):
                self.assertEqual(health.collect_t3_storage_health(home, os.getuid())[0][1], "available")
                token.write_text("private token fixture")
                token.chmod(0o666)
                advisory = health.collect_t3_storage_health(home, os.getuid())
                self.assertEqual(advisory[0][1], "deferred")
                self.assertIn("private parent directories", advisory[0][2])
                token.chmod(0o600)
                self.assertEqual(health.collect_t3_storage_health(home, os.getuid())[0][1], "available")
                root.chmod(0o755)
                result = health.collect_t3_storage_health(home, os.getuid())
                self.assertEqual(result[0][1], "failed")
                self.assertNotIn(temporary, str(result))
                self.assertNotIn("private token fixture", str(result))

    def test_t3_symlink_and_foreign_ownership_are_not_followed(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            root = home / ".t3"
            outside = home / "outside"
            outside.mkdir(mode=0o700)
            root.symlink_to(outside)
            self.assertEqual(health.collect_t3_storage_health(home, os.getuid())[0][1], "failed")
            root.unlink()
            root.mkdir(mode=0o700)
            self.assertEqual(health.collect_t3_storage_health(home, os.getuid() + 1)[0][1], "failed")

    def test_listeners_and_saved_rules_are_advisory_and_redacted(self):
        output = "LISTEN 0 511 0.0.0.0:3773 0.0.0.0:*\nLISTEN 0 511 127.0.0.1:47990 0.0.0.0:*\n"
        rules = "-A ufw-user-input -p tcp --dport 3773 -j ACCEPT\n# private-personal-data\n"
        with patch.object(health, "read_regular_file", return_value=rules.encode()):
            result = {name: (state, reason) for name, state, reason in
                      health.collect_network_health(lambda *_: ("ok", output), 1000)}
        self.assertEqual(result["network.t3"][0], "deferred")
        self.assertEqual(result["network.sunshine"][0], "available")
        self.assertIn("Unrestricted", result["network.firewall"][1])
        self.assertNotIn("private-personal", str(result))
        self.assertNotIn("0.0.0.0", str(result))

    def test_unavailable_listener_probe_never_claims_no_exposure(self):
        with patch.object(health, "read_regular_file", side_effect=PermissionError):
            result = health.collect_network_health(lambda *_: ("error", "private"), 1000)
        self.assertTrue(all(state == "deferred" for _, state, _ in result))
        self.assertIn("unknown", result[-1][2])

    def test_incomplete_listener_output_does_not_hide_valid_observations(self):
        with patch.object(health, "read_regular_file", return_value=b""):
            for row in ("private diagnostic", "LISTEN 0 1 *:bad *:*", "LISTEN 0 1 *:" + "1" * 5000 + " *:*"):
                output = row + "\nLISTEN 0 1 *:3773 *:*\n"
                result = {key: (state, detail) for key, state, detail in
                          health.collect_network_health(lambda *_: ("ok", output), 1000)}
                self.assertIn("Non-loopback", result["network.t3"][1])
                self.assertEqual(result["network.ssh"][0], "deferred")
                self.assertNotIn("private", str(result))

    def test_listener_scope_handles_local_aliases_and_ipv6(self):
        output = ("LISTEN 0 1 127.0.0.2:22 *:*\nLISTEN 0 1 [::1]:3773 *:*\n"
                  "LISTEN 0 1 [::ffff:127.0.0.1]:22 *:*\n"
                  "LISTEN 0 1 127.0.0.1%lo:2222 *:*\nLISTEN 0 1 [::]:47990 *:*\n")
        with patch.object(health, "read_regular_file", return_value=b""):
            result = {key: state for key, state, _ in health.collect_network_health(lambda *_: ("ok", output), 1000)}
        self.assertEqual(result["network.ssh"], "available")
        self.assertEqual(result["network.ssh-bootstrap"], "available")
        self.assertEqual(result["network.t3"], "available")
        self.assertEqual(result["network.sunshine"], "deferred")

    def test_invalid_saved_rules_leave_other_diagnostics_intact(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "user.rules"
            other = Path(temporary) / "user6.rules"
            other.write_text("")
            with patch.object(health, "UFW_RULE_FILES", (path, other)):
                for content in (b"private\xff", b"x" * (1024 * 1024 + 1), b"#" + b"x" * 9000):
                    path.write_bytes(content)
                    result = health.collect_network_health(lambda *_: ("ok", ""), 1000)
                    self.assertIn("unknown", result[-1][2])
                    self.assertNotIn("private", str(result))
                    self.assertEqual(result[0][1], "available")
                path.unlink()
                path.symlink_to(other)
                result = health.collect_network_health(lambda *_: ("ok", ""), 1000)
                self.assertIn("unknown", result[-1][2])
                other.write_text("-A ufw6-user-input -p tcp --dport 22 -j ACCEPT\n")
                result = health.collect_network_health(lambda *_: ("ok", ""), 1000)
                self.assertIn("Unrestricted", result[-1][2])

    def test_broad_allows_behind_full_protocol_guards_are_distinguished(self):
        rules = "\n".join([
            "-A ufw-user-input -p tcp --dport 3773 -s 192.168.68.0/22 -j ACCEPT",
            "-A ufw-user-input -p tcp --dport 3773 -j DROP",
            "-A ufw-user-input -p udp --dport 3773 -j DROP",
            "-A ufw-user-input -p tcp --dport 3773 -j ACCEPT",
            "-A ufw-user-input -p udp --dport 3773 -j ACCEPT",
        ])
        with patch.object(health, "read_regular_file", return_value=rules.encode()):
            result = health.collect_network_health(lambda *_: ("ok", ""), 1000)[-1]
        self.assertEqual(result[1], "deferred")
        self.assertIn("follow covering deny", result[2])
        self.assertIn("privileged verification", result[2])
        self.assertEqual(health._saved_remote_allows(rules.replace("ufw-user", "ufw6-user"),
                                                 "ufw6-user-input", 3773), (False, True))
        for broken in (rules.replace("-p udp --dport 3773 -j DROP", "-p udp --dport 3389 -j DROP"),
                       "-A ufw-user-input -j ACCEPT\n" + rules,
                       rules.replace("--dport 3773 -j DROP", "--dport 3773 -d 192.168.68.57 -j DROP"),
                       rules.replace("--dport 3773 -j DROP", "--dport 3773 -i wlan0 -j DROP")):
            self.assertTrue(health._saved_remote_allows(broken, "ufw-user-input", 3773)[0])

    def test_firewall_range_all_port_and_udp_allows_are_checked_only_in_input_chains(self):
        for rule in ("-p tcp --dport 22", "-p tcp --dport 2222",
                     "-p tcp -m multiport --dports 3000:5000", "", "-p udp --dport 47999",
                     "-p tcp --dport 47989", "-p tcp --dport 4001"):
            self.assertTrue(health._saved_remote_allows(
                f"-A ufw-user-input {rule} -j ACCEPT", "ufw-user-input", 4001)[0])
        for rule in ("-A ufw-user-output -p tcp --dport 3773 -j ACCEPT",
                     "-A ufw-user-input -p tcp --dport 1716 -j ACCEPT",
                     "-A ufw-user-input -p tcp --dport 3773 -s 192.168.68.0/22 -j ACCEPT"):
            self.assertEqual(health._saved_remote_allows(rule, "ufw-user-input", 3773), (False, False))

    def test_host_failures_are_bounded_summaries_not_raw_names(self):
        def probe(command, uid):
            if "--failed" in command:
                return "ok", "private-service.service loaded failed failed secret\n"
            if "-Qu" in command:
                return "ok", "package 1 -> 2\n"
            return "ok", "/dev/nvme0n1p2\n"
        self.restart.return_value = reboot.RebootNotice((), ("unknown",), False)
        with patch.object(health.shutil, "disk_usage", return_value=SimpleNamespace(free=1024)), \
                patch.object(Path, "is_dir", return_value=False):
            result = {name: (state, reason) for name, state, reason in health.collect_host_health(probe, 1000)}
        self.assertEqual(result["health.system-units"][0], "failed")
        self.assertEqual(result["health.kernel"][0], "deferred")
        self.assertEqual(result["health.capacity"][0], "failed")
        self.assertIn("stale", result["health.updates"][1])
        self.assertIn("shelly list-updates aur", result["health.updates"][1])
        self.assertIn("cachy-update may skip", result["health.updates"][1])
        self.assertIn("without a dm-crypt", result["health.encryption"][1])
        self.assertNotIn("secret", str(result))
        self.assertNotIn("nvme", str(result))

    def test_mirror_refresh_observations_are_read_only_and_do_not_claim_freshness(self):
        cases = [
            ("ok", "LoadState=loaded\nActiveState=failed\nResult=exit-code\n", "failed"),
            ("ok", "LoadState=loaded\nActiveState=inactive\nResult=timeout\n", "failed"),
            ("ok", "LoadState=loaded\nActiveState=inactive\nResult=success\n", "available"),
            ("ok", "LoadState=loaded\nActiveState=activating\nResult=success\n", "deferred"),
            ("ok", "LoadState=not-found\nActiveState=inactive\nResult=success\n", "deferred"),
            ("ok", "LoadState=masked\nActiveState=inactive\nResult=success\n", "deferred"),
            ("ok", "LoadState=loaded\nActiveState=inactive\nResult=private-result\n", "deferred"),
            ("ok", "LoadState=loaded\nActiveState=inactive\nResult=success\nprivate=secret\n", "deferred"),
            ("ok", "LoadState=loaded\nActiveState=inactive\nResult=success\nResult=success\n", "deferred"),
            ("ok", "private=secret\n", "deferred"),
            ("error", "private=secret\n", "deferred"),
        ]
        for status, output, expected in cases:
            calls = []

            def probe(command, uid):
                calls.append(command)
                self.assertEqual(uid, 1000)
                return (status, output) if "show" in command else ("ok", "")

            with self.subTest(output=output), \
                    patch.object(health.shutil, "disk_usage", return_value=SimpleNamespace(free=10 * 1024 ** 3)), \
                    patch.object(Path, "is_dir", return_value=True):
                result = {name: (state, reason) for name, state, reason in health.collect_host_health(probe, 1000)}
            self.assertEqual(result["health.mirrors"][0], expected)
            self.assertIn(["/usr/bin/systemctl", "show", "cachyos-rate-mirrors.service",
                           "--property=LoadState", "--property=ActiveState", "--property=Result"], calls)
            self.assertFalse(any(set(command) & {"sudo", "start", "restart", "reset-failed", "journalctl"}
                                 for command in calls))
            self.assertNotIn("secret", str(result))
            self.assertNotIn("private-result", str(result))
            if expected == "available":
                self.assertIn("freshness and connectivity are not verified", result["health.mirrors"][1])
            elif expected == "failed":
                self.assertIn("DNS/connectivity", result["health.mirrors"][1])

    def test_capacity_checks_home_separately_and_redacts_paths(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            def usage(path):
                return SimpleNamespace(free=(20 if path == "/" else 1) * 1024 ** 3)
            with patch.object(health.shutil, "disk_usage", side_effect=usage) as check:
                result = {name: (state, reason) for name, state, reason in
                          health.collect_host_health(lambda *_: ("error", ""), 1000, home=home)}
            self.assertEqual(result["health.capacity"][0], "available")
            self.assertEqual(result["health.home-capacity"][0], "failed")
            check.assert_any_call(str(home))
            self.assertNotIn(temporary, str(result))
            with patch.object(health.shutil, "disk_usage", side_effect=PermissionError):
                result = {name: state for name, state, _ in
                          health.collect_host_health(lambda *_: ("error", ""), 1000, home=home)}
            self.assertEqual(result["health.home-capacity"], "deferred")

    def test_selected_missing_tools_packages_and_service_fail(self):
        config = SetupConfig(system_type="agent_cachyos", host="localhost", username="human",
                             web_interfaces=["t3code"], install_sunshine=True, agent_tools=["codex"])
        with ExitStack() as stack:
            home = stack.enter_context(tempfile.TemporaryDirectory())
            stack.enter_context(patch.object(doctor.os, "getuid", return_value=1000))
            stack.enter_context(patch.object(doctor.os, "geteuid", return_value=1000))
            stack.enter_context(patch.object(doctor.pwd, "getpwuid", return_value=SimpleNamespace(pw_name="human", pw_dir=home)))
            stack.enter_context(patch.object(doctor, "is_cachyos", return_value=True))
            stack.enter_context(patch.object(doctor.platform, "machine", return_value="x86_64"))
            stack.enter_context(patch.object(doctor, "_owned_socket", return_value=True))
            stack.enter_context(patch.object(doctor, "_probe", side_effect=lambda cmd, uid: (
                ("ok", "LoadState=not-found\nActiveState=inactive\nUnitFileState=\n")
                if cmd[-1] == "basaltwater-cachyos-t3.service" else ("error", "private")
            )))
            stack.enter_context(patch.object(doctor.shutil, "which", return_value=None))
            stack.enter_context(patch.object(health, "collect_host_health", return_value=[]))
            stack.enter_context(patch.object(health, "collect_package_config_health", return_value=[]))
            stack.enter_context(patch.object(health, "collect_weekly_cleanup_health", return_value=[]))
            stack.enter_context(patch.object(health, "collect_network_health", return_value=[]))
            stack.enter_context(patch.object(health, "collect_sunshine_health", return_value=[]))
            records = {item["name"]: item for item in doctor.collect_cachyos_doctor(config=config)["capabilities"]}
            with patch.object(doctor.shutil, "which", return_value="/fixture/node"), \
                    patch.object(doctor, "_probe", return_value=("ok", "v26.10.0\n")):
                config.install_node = True
                versions = {item["name"]: item for item in doctor.collect_cachyos_doctor(config=config)["capabilities"]}
                self.assertEqual(versions["tool.node"]["version"], "26.10.0")
        self.assertEqual(records["service.t3code"]["state"], "failed")
        self.assertEqual(records["startup.t3code-web"]["state"], "failed")
        self.assertEqual(records["tool.git"]["state"], "failed")
        self.assertEqual(records["package.sunshine"]["state"], "failed")
        self.assertFalse(records["package.firefox"]["selected"])
        self.assertEqual(records["package.firefox"]["state"], "deferred")


if __name__ == "__main__":
    unittest.main()

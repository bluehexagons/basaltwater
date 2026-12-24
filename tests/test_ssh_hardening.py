"""Regression coverage for effective SSH policy and drop-in migration."""

from __future__ import annotations

import base64
from contextlib import ExitStack, contextmanager, nullcontext
import hashlib
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from lib.config import SetupConfig
from common.build_ssh_admission import (
    SSH_ADMISSION_LOCK_DIR,
    admission_content,
    cleanup_legacy_ssh_admission_lock,
    ssh_admission_lock,
)
from security import security_steps as ssh


EFFECTIVE = """permitrootlogin without-password
passwordauthentication no
kbdinteractiveauthentication no
pubkeyauthentication yes
authenticationmethods publickey
permitemptypasswords no
x11forwarding no
allowgroups remoteusers
port 22
listenaddress 0.0.0.0:22
"""


@contextmanager
def transport_ssh_fixture(base: Path, role: str):
    """Exercise real admission publication using only temporary files/fake SSH."""
    from common import build_host_steps as host, build_target_steps as target

    other = target if role == "build-host" else host
    path = base / "ssh-hardening.conf"
    path.write_text("# Managed by basaltwater - SSH hardening drop-in.\n"
                    "PermitRootLogin prohibit-password\nPasswordAuthentication no\n"
                    "KbdInteractiveAuthentication no\nPubkeyAuthentication yes\n"
                    "AuthenticationMethods publickey\nClientAliveInterval 300\n"
                    "AllowGroups remoteusers\n")
    path.chmod(0o600)

    def command(command, **_kwargs):
        if " -T " in command:
            # Debian 13 renders each AllowGroups entry on its own line.
            output = "\n".join(
                "\n".join("allowgroups " + name for name in line.split()[1:])
                if line.startswith("AllowGroups ") else line.lower()
                for line in path.read_text().splitlines() if not line.startswith("#"))
            output += "\nport 22\nlistenaddress 0.0.0.0:22\npermitemptypasswords no\nx11forwarding no\n"
        elif command.startswith("id -nG "):
            name = command.split()[-1]
            output = "root remoteusers" if name == "root" else name
        else:
            output = ""
        return SimpleNamespace(returncode=0, stdout=output, stderr="")

    with ExitStack() as stack:
        stack.enter_context(patch.object(other, "MARKER_PATH", str(base / "other-role/missing")))
        stack.enter_context(patch.object(ssh, "_SSHD_DROPIN_DIR", str(base)))
        stack.enter_context(patch.object(ssh, "_SSH_ADMISSION_LOCK_DIR", str(base / "locks")))
        (base / "locks").mkdir(mode=0o700, exist_ok=True)
        stack.enter_context(patch.object(ssh, "_SSHD_DROPIN_FILE", str(path)))
        stack.enter_context(patch.object(ssh, "_LEGACY_SSHD_DROPIN_FILE", str(base / "legacy.conf")))
        stack.enter_context(patch.object(ssh.shutil, "which", return_value="/usr/sbin/sshd"))
        stack.enter_context(patch.object(ssh, "is_dry_run", return_value=False))
        stack.enter_context(patch.object(ssh, "can_manage_system_services", return_value=True))
        stack.enter_context(patch.object(ssh, "_verify_ssh_matches"))
        stack.enter_context(patch.object(ssh, "_verify_ssh_service_listeners"))
        run = stack.enter_context(patch.object(ssh, "run", side_effect=command))
        activate = stack.enter_context(patch.object(ssh, "_activate_ssh_service"))
        yield path, run, activate


class TestManagedSSHGroupSyntax(unittest.TestCase):
    def test_both_roles_union_and_sequential_migration_do_not_grant_unmigrated_access(self):
        from common import build_host_steps as host, build_target_steps as target
        from common import build_ssh_admission as admission
        from lib.builds.protocol import encode_document

        host_name, target_name = host._transport_username("alice"), target._username("alice")
        host_content = admission_content("build-host", [host_name])
        target_content = admission_content("build-target", [target_name])
        wire = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + bytes([1]) * 32
        host_marker = host._empty_marker()
        host_marker["principals"]["alice"] = {
            "username": host_name, "uid": 2001, "gid": 2002,
            "key": "ssh-ed25519 " + base64.b64encode(wire).decode("ascii"),
            "managed": True, "auth_managed": True, "sudo_managed": True,
            "sudo_hashes": ["a" * 64],
        }
        host_marker["files"]["ssh"] = [hashlib.sha256(host_content).hexdigest()]
        target_marker = {"schema": 2, "state": "enabled", "principals": {"alice": {"uid": 3001, "gid": 3002}},
                         "files": {target.CONFIG_PATH: "b" * 64,
                                   target._file_paths("alice")[1]: "c" * 64,
                                   target.SSH_ADMISSION_PATH: hashlib.sha256(target_content).hexdigest()},
                         "pending": None}
        files = {host.SSH_ADMISSION_PATH: host_content, target.SSH_ADMISSION_PATH: target_content}

        def read(path, **_kwargs):
            if path == host.MARKER_PATH:
                return encode_document(host_marker)
            if path == target.MARKER_PATH:
                return encode_document(target_marker)
            return files.get(path)

        with patch.object(admission, "read_protected", side_effect=read), \
             patch.object(host, "_require_exclusive_transport_account") as host_identity, \
             patch.object(target, "_identity") as target_identity:
            self.assertEqual(admission.managed_transport_groups(), [host_name, target_name])
            host_identity.assert_called_once_with(host_name, host.SSH_ROOT + "/" + host_name.removeprefix("bw-build-"),
                                                  2001, 2002)
            target_identity.assert_called_once_with("alice", {"uid": 3001, "gid": 3002})
            # An unmigrated schema-2 peer remains blocked until its own guarded
            # enrollment, while the first role can still refresh its admission.
            del target_marker["files"][target.SSH_ADMISSION_PATH]
            del files[target.SSH_ADMISSION_PATH]
            with self.assertRaisesRegex(RuntimeError, "Rerun build-target enrollment"):
                admission.managed_transport_groups()
            self.assertEqual(admission.managed_transport_groups(require_admission=False), [host_name])
            self.assertEqual(admission.managed_transport_groups(exclude_role="build-host", require_admission=False), [])
            files[target.SSH_ADMISSION_PATH] = target_content
            with self.assertRaisesRegex(ValueError, "Unowned, missing or modified"):
                admission.managed_transport_groups(require_admission=False)
            files.pop(target.SSH_ADMISSION_PATH)
            target_marker["schema"] = 1
            with self.assertRaisesRegex(ValueError, "Legacy build-target"):
                admission.managed_transport_groups(require_admission=False)

    def test_shared_lock_refuses_busy_or_unsafe_inode_and_retains_it(self):
        from tests.test_build_target_maintenance import root_view

        with tempfile.TemporaryDirectory() as temporary, root_view():
            parent = Path(temporary)
            parent.chmod(0o755)
            path = parent / ".basaltwater-ssh-admission.lock"
            with ssh_admission_lock(str(parent)):
                inode = path.stat().st_ino
                with self.assertRaisesRegex(RuntimeError, "update is active"):
                    with ssh_admission_lock(str(parent)):
                        self.fail("Acquired a held SSH policy lock")
            with ssh_admission_lock(str(parent)):
                self.assertEqual(path.stat().st_ino, inode)
            path.chmod(0o666)
            with self.assertRaisesRegex(ValueError, "Unsafe shared SSH admission lock"):
                with ssh_admission_lock(str(parent)):
                    self.fail("Accepted unsafe SSH policy lock")
            self.assertEqual(path.stat().st_ino, inode)

    def test_lock_default_dir_is_outside_sshd_config_d_and_legacy_lock_is_cleaned(self):
        from tests.test_build_target_maintenance import root_view

        self.assertFalse(SSH_ADMISSION_LOCK_DIR.startswith("/etc/ssh"))
        with tempfile.TemporaryDirectory() as temporary, root_view():
            dropin_dir = Path(temporary)
            dropin_dir.chmod(0o755)
            legacy_lock = dropin_dir / ".basaltwater-ssh-admission.lock"
            legacy_lock.write_bytes(b"")
            legacy_lock.chmod(0o600)
            cleanup_legacy_ssh_admission_lock(str(dropin_dir))
            self.assertFalse(legacy_lock.exists())

            # Non-empty or non-0600 files are left untouched.
            legacy_lock.write_bytes(b"operator data")
            legacy_lock.chmod(0o600)
            cleanup_legacy_ssh_admission_lock(str(dropin_dir))
            self.assertTrue(legacy_lock.exists())

    def test_literal_groups_only_and_role_separation(self):
        for role, prefix in (("build-host", "bw-build-"), ("build-target", "bw-target-")):
            name = prefix + "0123456789ab"
            self.assertEqual(admission_content(role, [name, name]), (name + "\n").encode())
            for invalid in (prefix + "*", name + "\n", name + ",root", "root", "remoteusers",
                            "basaltwater-build", prefix + "ABCDEF012345", prefix + "123", "!" + name):
                with self.subTest(role=role, name=invalid), self.assertRaises(ValueError):
                    admission_content(role, [invalid])
        with self.assertRaises(ValueError):
            admission_content("build-host", ["bw-target-0123456789ab"])


class TestSSHMatchAndSocketPolicy(unittest.TestCase):
    def test_scans_match_and_conditional_include_even_for_other_peers(self):
        with tempfile.TemporaryDirectory() as directory:
            main = Path(directory) / "sshd_config"
            extra = main.with_name("extra.conf")
            main.write_text("Match Address 192.0.2.0/24 LocalPort 22\n  Include extra.conf\n")
            with patch.object(ssh, "_SSHD_CONFIG", str(main)):
                for content in (
                    "Match all\nKbdInteractiveAuthentication=yes\n",
                    "Match LocalAddress 198.51.100.7\nDisableForwarding no\n",
                    "AllowGroups = remoteusers operator\n",
                ):
                    with self.subTest(content=content), self.assertRaisesRegex(RuntimeError, "extra.conf:.*conflicts"):
                        extra.write_text(content)
                        ssh._verify_ssh_matches(main)
                extra.write_text("PasswordAuthentication no\nDisableForwarding = yes\nBanner /etc/issue\n")
                ssh._verify_ssh_matches(main)

    def test_checks_socket_and_running_daemon_ports(self):
        def socket(port):
            return _result(f"LoadState=loaded\nActiveState=active\nListen=[::]:{port} (Stream)\nTriggers=ssh.service\nAccept=no\n")

        missing = _result("LoadState=not-found\n", returncode=1)
        service = _result("LoadState=loaded\nExecStart={ path=/usr/sbin/sshd ; argv[]=/usr/sbin/sshd -D ; status=0/0 }\n")
        with patch.object(ssh, "run", side_effect=[socket(22), missing, service, missing, _result()]):
            ssh._verify_ssh_service_listeners()
        with patch.object(ssh, "run", return_value=socket(2222)):
            with self.assertRaisesRegex(RuntimeError, "ssh.socket on TCP 22"):
                ssh._verify_ssh_service_listeners()
        listening = _result('LISTEN 0 128 0.0.0.0:2222 0.0.0.0:* users:(("sshd",pid=10,fd=3))\n')
        with patch.object(ssh, "run", side_effect=[socket(22), missing, service, missing, listening]):
            with self.assertRaisesRegex(RuntimeError, "running sshd listener on TCP 22"):
                ssh._verify_ssh_service_listeners()

    def test_loaded_service_cannot_bypass_verified_configuration_with_daemon_options(self):
        missing = _result("LoadState=not-found\n", returncode=1)
        with tempfile.TemporaryDirectory() as directory:
            defaults = Path(directory) / "ssh"
            for arguments, options, accepted in (
                ("-D $SSHD_OPTS", '"-4 -e"', True),
                ("-D $SSHD_OPTS", '"-p 2222"', False),
                ("-D -f /alternate/sshd_config", "", False),
            ):
                with self.subTest(arguments=arguments, options=options):
                    defaults.write_text(f"# Fixture\nSSHD_OPTS={options}\n")
                    service = _result(
                        "LoadState=loaded\n"
                        f"ExecStart={{ path=/usr/sbin/sshd ; argv[]=/usr/sbin/sshd {arguments} ; status=0/0 }}\n"
                        f"EnvironmentFiles={defaults} (ignore_errors=yes)\n"
                    )
                    expectation = nullcontext() if accepted else self.assertRaisesRegex(RuntimeError, "can override")
                    with patch.object(ssh, "_SSHD_ENVIRONMENT_FILE", defaults), expectation, \
                         patch.object(ssh, "run", side_effect=[missing, missing, service, missing, _result()]):
                        ssh._verify_ssh_service_listeners()


class TestEffectiveSSHPolicy(unittest.TestCase):
    def setUp(self):
        self.config = SetupConfig(host="pve1", username="root", system_type="server_proxmox")
        self.enterContext(patch.dict(os.environ, {"SSH_CONNECTION": "198.51.100.10 12345 192.0.2.10 22"}))
        self.enterContext(patch.object(ssh, "can_manage_system_services", return_value=True))
        self.activate = self.enterContext(patch.object(ssh, "_activate_ssh_service"))
        self.enterContext(patch.object(ssh, "_verify_ssh_matches"))
        self.enterContext(patch.object(ssh, "_verify_ssh_service_listeners"))
        self.managed_groups = self.enterContext(patch.object(ssh, "managed_transport_groups", return_value=[]))
        self.enterContext(patch.object(ssh, "ssh_admission_lock", side_effect=lambda _: nullcontext()))

    def test_conflicting_password_setting_or_missing_group_is_rejected(self):
        for output, groups, error in (
            (EFFECTIVE.replace("passwordauthentication no", "passwordauthentication yes"), "root remoteusers", "passwordauthentication"),
            (EFFECTIVE, "root", "member of remoteusers"),
            ("", "root remoteusers", "conflicts"),
            (EFFECTIVE.replace("authenticationmethods publickey", "authenticationmethods publickey,password"), "root remoteusers", "authenticationmethods"),
            (EFFECTIVE.replace("authenticationmethods publickey", "authenticationmethods any") + "gssapiauthentication yes\n", "root remoteusers", "authenticationmethods"),
        ):
            with self.subTest(error=error), patch.object(ssh, "run") as run:
                run.side_effect = [SimpleNamespace(returncode=0, stdout=output), SimpleNamespace(returncode=0, stdout=groups)]
                with self.assertRaisesRegex(RuntimeError, error):
                    ssh._verify_ssh_policy("/usr/sbin/sshd", self.config)

    def test_checks_root_and_setup_identity_with_current_peer(self):
        self.config.username = "agent"
        with patch.object(ssh, "run") as run:
            run.side_effect = lambda command, **kwargs: SimpleNamespace(
                returncode=0, stdout=EFFECTIVE if " -T " in command else "remoteusers"
            )
            ssh._verify_ssh_policy("/usr/sbin/sshd", self.config)
        commands = [call.args[0] for call in run.call_args_list]
        self.assertIn("/usr/sbin/sshd -T -C user=root,host=198.51.100.10,addr=198.51.100.10,laddr=192.0.2.10,lport=22", commands)
        self.assertIn("/usr/sbin/sshd -T -C user=agent,host=198.51.100.10,addr=198.51.100.10,laddr=192.0.2.10,lport=22", commands)

    def test_custom_effective_ports_are_refused(self):
        for output in (EFFECTIVE + "port 2222\n", EFFECTIVE + "listenaddress [::]:2222\n"):
            with patch.object(ssh, "run", return_value=_result(output)):
                with self.assertRaisesRegex(RuntimeError, "every configured sshd listener on TCP 22"):
                    ssh._verify_ssh_policy("/usr/sbin/sshd", self.config)

    def test_checks_both_roles_without_requiring_transport_remoteusers_membership(self):
        names = ["bw-build-0123456789ab", "bw-target-0123456789ab"]
        self.managed_groups.return_value = names
        output = EFFECTIVE.replace("allowgroups remoteusers", "allowgroups remoteusers " + " ".join(names))

        def command(command, **_kwargs):
            name = command.split()[-1]
            return SimpleNamespace(returncode=0, stdout=output if " -T " in command else
                                   "remoteusers" if name == "root" else name)

        with patch.object(ssh, "run", side_effect=command) as run:
            ssh._verify_ssh_policy("/usr/sbin/sshd", self.config)
        self.assertEqual(sum(" -T " in call.args[0] for call in run.call_args_list), 3)

    def test_allowgroups_uses_exact_union_across_single_or_repeated_lines(self):
        names = ["bw-build-0123456789ab", "bw-target-0123456789ab"]
        expected = ["remoteusers", *names]
        cases = [
            ([" ".join(expected)], True),
            (expected, True),
            ([names[1], "remoteusers " + names[0], names[1]], True),
            (["remoteusers", names[0]], False),
            ([names[0], names[1]], False),
            (["intruder", *expected], False),
            ([*expected, "intruder"], False),
            (["bw-*", *expected], False),
            (["remoteusers", names[0], "bw-target-*"], False),
            ([*expected, "!root"], False),
            ([" ".join([*expected, "intruder"])], False),
            ([], False),
        ]
        for entries, accepted in cases:
            output = EFFECTIVE.replace("allowgroups remoteusers\n", "".join(
                "allowgroups " + entry + "\n" for entry in entries))

            def command(command, **_kwargs):
                name = command.split()[-1]
                return SimpleNamespace(returncode=0, stdout=output if " -T " in command else
                                       "remoteusers" if name == "root" else name)

            with self.subTest(entries=entries), patch.object(ssh, "run", side_effect=command) as run:
                if accepted:
                    # Enrollment refresh uses config=None; hardening uses config.
                    for config in (None, self.config):
                        ssh._verify_ssh_policy("/usr/sbin/sshd", config, names)
                    self.assertEqual(sum(" -T " in call.args[0] for call in run.call_args_list), 6)
                else:
                    with self.assertRaisesRegex(RuntimeError, "allowgroups"):
                        ssh._verify_ssh_policy("/usr/sbin/sshd", None, names)
                    self.assertFalse(any(call.args[0].startswith("id -nG ") for call in run.call_args_list))

    def test_effective_conflict_rolls_back_and_never_reloads(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "00-basaltwater-hardening.conf"
            path.write_text("# previous configuration\n")
            with (
                patch.object(ssh, "_SSHD_DROPIN_DIR", root),
                patch.object(ssh, "_SSHD_DROPIN_FILE", str(path)),
                patch.object(ssh, "_LEGACY_SSHD_DROPIN_FILE", str(Path(root) / "99-legacy.conf")),
                patch.object(ssh, "shutil") as shutil,
                patch.object(ssh, "is_dry_run", return_value=False),
                patch.object(ssh, "run") as run,
            ):
                shutil.which.return_value = "/usr/sbin/sshd"
                run.side_effect = lambda command, **kwargs: SimpleNamespace(
                    returncode=0, stdout=EFFECTIVE.replace("passwordauthentication no", "passwordauthentication yes")
                )
                with self.assertRaisesRegex(RuntimeError, "passwordauthentication"):
                    ssh.harden_ssh(self.config)
            self.assertEqual(path.read_text(), "# previous configuration\n")
            self.activate.assert_not_called()

    def test_managed_legacy_migration_and_rerun_verify_without_rewriting(self):
        with tempfile.TemporaryDirectory() as root:
            path, legacy = Path(root) / "00-new.conf", Path(root) / "99-old.conf"
            legacy.write_text("# Managed by basaltwater - SSH hardening drop-in.\nPasswordAuthentication no\n")
            with (
                patch.object(ssh, "_SSHD_DROPIN_DIR", root),
                patch.object(ssh, "_SSHD_DROPIN_FILE", str(path)),
                patch.object(ssh, "_LEGACY_SSHD_DROPIN_FILE", str(legacy)),
                patch.object(ssh, "shutil") as shutil,
                patch.object(ssh, "is_dry_run", return_value=False),
                patch.object(ssh, "run") as run,
            ):
                shutil.which.return_value = "/usr/sbin/sshd"
                run.side_effect = lambda command, **kwargs: SimpleNamespace(
                    returncode=0, stdout=EFFECTIVE if " -T " in command else "remoteusers"
                )
                ssh.harden_ssh(self.config)
                self.assertFalse(legacy.exists())
                self.activate.assert_called_once_with(changed=True)
                run.reset_mock()
                self.activate.reset_mock()
                with patch.object(ssh, "write_text_atomic") as write:
                    ssh.harden_ssh(self.config)
                    write.assert_not_called()
                self.assertTrue(any(" -T " in call.args[0] for call in run.call_args_list))
                self.activate.assert_called_once_with(changed=False)
                legacy.write_text("# operator-owned\n")
                ssh.harden_ssh(self.config)
                self.assertEqual(legacy.read_text(), "# operator-owned\n")

    def test_legacy_migration_verifies_final_policy_and_restores_files_on_conflict(self):
        with tempfile.TemporaryDirectory() as root:
            path, legacy = Path(root) / "00-new.conf", Path(root) / "99-old.conf"
            legacy_content = "# Managed by basaltwater - SSH hardening drop-in.\nPasswordAuthentication no\n"
            legacy.write_text(legacy_content)

            def verify(*_):
                self.assertFalse(legacy.exists())
                raise RuntimeError("Effective SSH policy conflicts")

            with (
                patch.object(ssh, "_SSHD_DROPIN_DIR", root),
                patch.object(ssh, "_SSHD_DROPIN_FILE", str(path)),
                patch.object(ssh, "_LEGACY_SSHD_DROPIN_FILE", str(legacy)),
                patch.object(ssh.shutil, "which", return_value="/usr/sbin/sshd"),
                patch.object(ssh, "is_dry_run", return_value=False),
                patch.object(ssh, "run", return_value=SimpleNamespace(returncode=0)),
                patch.object(ssh, "_verify_ssh_policy", side_effect=verify),
            ):
                with self.assertRaisesRegex(RuntimeError, "Effective SSH policy conflicts"):
                    ssh.harden_ssh(self.config)
            self.assertFalse(path.exists())
            self.assertEqual(legacy.read_text(), legacy_content)
            self.activate.assert_not_called()

    def test_activation_failure_restores_both_dropins_before_service_recovery(self):
        for previous in (None, "# previous configuration\n"):
            with self.subTest(previous=previous), tempfile.TemporaryDirectory() as root:
                path, legacy = Path(root) / "00-new.conf", Path(root) / "99-old.conf"
                legacy_content = "# Managed by basaltwater - SSH hardening drop-in.\nPasswordAuthentication no\n"
                legacy.write_text(legacy_content)
                if previous is not None:
                    path.write_text(previous)
                attempts = []

                def activate(**kwargs):
                    attempts.append(kwargs)
                    if len(attempts) == 1:
                        self.assertFalse(legacy.exists())
                        raise RuntimeError("SSH service activation failed")
                    self.assertEqual(path.read_text() if path.exists() else None, previous)
                    self.assertEqual(legacy.read_text(), legacy_content)

                self.activate.side_effect = activate
                with (
                    patch.object(ssh, "_SSHD_DROPIN_DIR", root),
                    patch.object(ssh, "_SSHD_DROPIN_FILE", str(path)),
                    patch.object(ssh, "_LEGACY_SSHD_DROPIN_FILE", str(legacy)),
                    patch.object(ssh.shutil, "which", return_value="/usr/sbin/sshd"),
                    patch.object(ssh, "is_dry_run", return_value=False),
                    patch.object(ssh, "run") as run,
                ):
                    run.side_effect = lambda command, **_: SimpleNamespace(
                        returncode=0, stdout=EFFECTIVE if " -T " in command else "remoteusers"
                    )
                    with self.assertRaisesRegex(RuntimeError, "SSH service activation failed"):
                        ssh.harden_ssh(self.config)
                self.assertEqual(attempts, [{"changed": True}, {"changed": True}])
                self.assertEqual(path.read_text() if path.exists() else None, previous)
                self.assertEqual(legacy.read_text(), legacy_content)

    def test_oci_validates_configuration_without_systemd_activation(self):
        with (
            tempfile.TemporaryDirectory() as root,
            patch.object(ssh, "_SSHD_DROPIN_DIR", root),
            patch.object(ssh, "_SSHD_DROPIN_FILE", str(Path(root) / "00-new.conf")),
            patch.object(ssh, "_LEGACY_SSHD_DROPIN_FILE", str(Path(root) / "99-old.conf")),
            patch.object(ssh.shutil, "which", return_value="/usr/sbin/sshd"),
            patch.object(ssh, "is_dry_run", return_value=False),
            patch.object(ssh, "can_manage_system_services", return_value=False) as capability,
            patch.object(ssh, "run") as run,
        ):
            self.config.machine_type = "oci"
            run.side_effect = lambda command, **_: SimpleNamespace(
                returncode=0, stdout=EFFECTIVE if " -T " in command else "remoteusers"
            )
            ssh.harden_ssh(self.config)
        self.assertTrue(capability.call_args_list)
        self.assertTrue(all(call.args == ("oci",) for call in capability.call_args_list))
        self.activate.assert_not_called()


def _result(stdout="", returncode=0, stderr=""):
    return SimpleNamespace(stdout=stdout, returncode=returncode, stderr=stderr)


class TestSSHServiceActivation(unittest.TestCase):
    def setUp(self):
        self.run = self.enterContext(patch.object(ssh, "run"))
        self.clock = self.enterContext(patch.object(ssh, "time"))
        self.now = 0.0
        self.clock.monotonic.side_effect = lambda: self.now
        self.clock.sleep.side_effect = self.advance_clock

    def advance_clock(self, seconds):
        self.now += seconds

    def commands(self):
        return [call.args[0] for call in self.run.call_args_list]

    def test_active_service_reloads_once_and_never_tries_its_alias(self):
        self.run.side_effect = [_result("loaded"), _result("active"), _result(), _result("active")]
        ssh._activate_ssh_service(changed=True)
        self.assertIn("systemctl reload ssh.service", self.commands())
        self.assertFalse(any("sshd.service" in command or "restart" in command for command in self.commands()))

    def test_reload_and_start_wait_for_transitional_states_to_become_active(self):
        for initial, transition, action in (
            ("active", "reloading", "reload"),
            ("failed", "activating", "start"),
        ):
            with self.subTest(action=action):
                self.run.reset_mock()
                self.clock.sleep.reset_mock()
                self.run.side_effect = [
                    _result("loaded"), _result(initial), _result(),
                    _result(transition), _result(transition), _result("active"),
                ]
                ssh._activate_ssh_service(changed=True)
                mutations = [command for command in self.commands()
                             if command.startswith(("systemctl reload ", "systemctl start ", "systemctl restart "))]
                self.assertEqual(mutations, [f"systemctl {action} ssh.service"])
                self.assertNotIn("journalctl -u ssh.service -n 20 --no-pager", self.commands())
                self.assertEqual(self.clock.sleep.call_count, 2)

    def test_persistent_transition_times_out_with_service_diagnostics(self):
        for transition in ("reloading", "activating"):
            with self.subTest(transition=transition):
                self.now = 0.0
                self.run.reset_mock()
                initial_results = iter([_result("loaded"), _result("active"), _result()])

                def run(command, **kwargs):
                    if command == "systemctl is-active ssh.service" and self.now > 0:
                        self.assertGreater(kwargs["timeout"], 0)
                        self.assertLessEqual(kwargs["timeout"], 30 - self.now)
                        return _result(transition)
                    if command.startswith("journalctl "):
                        return _result("journal details")
                    return next(initial_results, _result(transition))

                self.run.side_effect = run
                with self.assertRaisesRegex(RuntimeError, f"service is {transition}"):
                    ssh._activate_ssh_service(changed=True)
                self.assertEqual(self.now, 30)
                self.assertIn("journalctl -u ssh.service -n 20 --no-pager", self.commands())
                self.assertFalse(any("systemctl start " in command or "restart" in command
                                     for command in self.commands()))

    def test_unchanged_active_service_is_not_reloaded(self):
        self.run.side_effect = [_result("loaded"), _result("active")]
        ssh._activate_ssh_service(changed=False)
        self.assertEqual(len(self.commands()), 2)

    def test_inactive_or_failed_service_starts_even_when_config_is_unchanged(self):
        for state in ("inactive", "failed"):
            with self.subTest(state=state):
                self.run.reset_mock()
                results = [_result("loaded"), _result(state, 3)]
                if state == "inactive":
                    results.append(_result(returncode=3))
                self.run.side_effect = results + [_result(), _result("active")]
                ssh._activate_ssh_service(changed=False)
                self.assertIn("systemctl start ssh.service", self.commands())
                self.assertNotIn("systemctl reload ssh.service", self.commands())

    def test_idle_socket_activation_is_preserved(self):
        for changed in (False, True):
            with self.subTest(changed=changed):
                self.run.reset_mock()
                self.run.side_effect = [_result("loaded"), _result("inactive", 3), _result()]
                ssh._activate_ssh_service(changed=changed)
                self.assertEqual(self.commands()[-1], "systemctl is-active --quiet ssh.socket sshd.socket")
                self.assertEqual(len(self.commands()), 3)

    def test_failed_service_is_recovered_even_when_socket_activation_is_configured(self):
        self.run.side_effect = [_result("loaded"), _result("failed", 3), _result(), _result("active")]
        ssh._activate_ssh_service(changed=True)
        self.assertIn("systemctl start ssh.service", self.commands())
        self.assertFalse(any(".socket" in command for command in self.commands()))

    def test_failed_reload_that_stops_daemon_recovers_with_start(self):
        self.run.side_effect = [
            _result("loaded"), _result("active"), _result(returncode=1, stderr="reload failed"),
            _result("reloading"), _result("failed", 3), _result(),
            _result("activating", 3), _result("active"),
        ]
        ssh._activate_ssh_service(changed=True)
        self.assertEqual([command for command in self.commands() if command.startswith("systemctl start")],
                         ["systemctl start ssh.service"])
        self.assertFalse(any("sshd.service" in command or "restart" in command for command in self.commands()))

    def test_failed_reload_of_still_running_service_is_reported_without_restart(self):
        self.run.side_effect = [
            _result("loaded"), _result("active"), _result(returncode=1, stderr="reload failed"),
            _result("reloading"), _result("active"), _result("journal details"),
        ]
        with self.assertRaisesRegex(RuntimeError, "reload failed"):
            ssh._activate_ssh_service(changed=True)
        self.assertIn("journalctl -u ssh.service -n 20 --no-pager", self.commands())
        self.assertFalse(any("start " in command for command in self.commands()))

    def test_sshd_unit_is_selected_only_when_ssh_unit_is_missing(self):
        self.run.side_effect = [_result("not-found", 1), _result("loaded"), _result("inactive", 3),
                                _result(returncode=3), _result(), _result("active")]
        ssh._activate_ssh_service(changed=True)
        self.assertIn("systemctl start sshd.service", self.commands())
        self.assertNotIn("systemctl start ssh.service", self.commands())

    def test_masked_missing_and_unreadable_units_fail_without_mutation(self):
        for results in (
            [_result("masked")], [_result("not-found", 1), _result("not-found", 1)],
            [_result("", 1, "cannot connect to systemd")], [_result("loaded"), _result("unknown", 3)],
        ):
            with self.subTest(results=results):
                self.run.reset_mock()
                self.run.side_effect = results
                with self.assertRaises(RuntimeError):
                    ssh._activate_ssh_service(changed=True)
                self.assertFalse(any("systemctl start " in command or "systemctl reload " in command
                                     or "unmask" in command for command in self.commands()))

    def test_failed_start_or_nonactive_final_state_fails_with_bounded_diagnostics(self):
        for status, result in (("failed", _result(returncode=1, stderr="port already in use")),
                               ("inactive", _result())):
            with self.subTest(status=status):
                self.run.reset_mock()
                self.run.side_effect = [_result("loaded"), _result("inactive", 3),
                                        _result(returncode=3), result, _result(status, 3), _result("journal details")]
                with self.assertRaisesRegex(RuntimeError, "SSH service activation failed"):
                    ssh._activate_ssh_service(changed=True)
                self.assertEqual(self.run.call_args.kwargs["timeout"], 15)

    def test_journal_failure_preserves_the_original_service_error(self):
        self.run.side_effect = [
            _result("loaded"), _result("inactive", 3), _result(returncode=3),
            _result(returncode=1, stderr="port already in use"), _result("failed", 3),
            TimeoutError("journal unavailable"),
        ]
        with self.assertRaisesRegex(RuntimeError, "port already in use"):
            ssh._activate_ssh_service(changed=False)


class TestSSHConfigValidation(unittest.TestCase):
    def setUp(self):
        self.run = self.enterContext(patch.object(ssh, "run"))
        self.root = self.enterContext(tempfile.TemporaryDirectory())
        self.runtime = Path(self.root) / "sshd"
        self.enterContext(patch.object(ssh, "_SSHD_RUNTIME_DIR", str(self.runtime)))
        self.enterContext(patch.object(ssh.os, "geteuid", return_value=0))

    def missing_runtime(self):
        return _result(returncode=255, stderr=f"Missing privilege separation directory: {self.runtime}\n")

    def test_missing_runtime_is_created_before_validation_is_retried(self):
        self.run.side_effect = [self.missing_runtime(), _result()]
        with patch.object(ssh.os, "lstat", side_effect=lambda _: SimpleNamespace(
            st_uid=0, st_mode=self.runtime.stat().st_mode,
        )):
            ssh._validate_ssh_config("/usr/sbin/sshd")
        self.assertTrue(self.runtime.is_dir())
        self.assertFalse(self.runtime.stat().st_mode & 0o022)
        self.assertEqual(self.run.call_count, 2)
        self.assertTrue(all(call.args[0] == "/usr/sbin/sshd -t" for call in self.run.call_args_list))

    def test_unrelated_validation_error_never_creates_runtime_directory(self):
        self.run.return_value = _result(returncode=255, stderr="Bad configuration option")
        with self.assertRaisesRegex(RuntimeError, "Bad configuration option"):
            ssh._validate_ssh_config("/usr/sbin/sshd")
        self.assertFalse(self.runtime.exists())
        self.run.assert_called_once()

    def test_retry_failure_is_reported(self):
        self.run.side_effect = [self.missing_runtime(), _result(returncode=255, stderr="no hostkeys available")]
        with patch.object(ssh.os, "lstat", return_value=SimpleNamespace(st_uid=0, st_mode=0o40755)):
            with self.assertRaisesRegex(RuntimeError, "no hostkeys available"):
                ssh._validate_ssh_config("/usr/sbin/sshd")

    def test_unsafe_runtime_paths_are_rejected_without_replacing_them(self):
        for kind in ("file", "symlink", "writable", "wrong-owner"):
            with self.subTest(kind=kind):
                if kind == "file":
                    self.runtime.write_text("keep")
                elif kind == "symlink":
                    self.runtime.symlink_to(self.root, target_is_directory=True)
                else:
                    self.runtime.mkdir(mode=0o777 if kind == "writable" else 0o755)
                    if kind == "writable":
                        self.runtime.chmod(0o777)
                mode = self.runtime.lstat().st_mode
                self.run.reset_mock()
                self.run.return_value = self.missing_runtime()
                with patch.object(ssh.os, "lstat", return_value=SimpleNamespace(
                    st_uid=1000 if kind == "wrong-owner" else 0, st_mode=mode,
                )):
                    with self.assertRaisesRegex(RuntimeError, "root-owned directory"):
                        ssh._validate_ssh_config("/usr/sbin/sshd")
                self.run.assert_called_once()
                if kind in {"file", "symlink"}:
                    self.runtime.unlink()
                else:
                    self.runtime.rmdir()

    def test_nonroot_validation_does_not_create_runtime_directory(self):
        self.run.return_value = self.missing_runtime()
        with patch.object(ssh.os, "geteuid", return_value=1000):
            with self.assertRaisesRegex(RuntimeError, "Root privileges"):
                ssh._validate_ssh_config("/usr/sbin/sshd")
        self.assertFalse(self.runtime.exists())


class TestBuildHostSSHRecovery(unittest.TestCase):
    """Run failed tool enrollment through hardening and the real role installer."""

    def setUp(self):
        from common import build_host_steps as host
        from tests.test_build_host_setup import BuildHostTransportIntegrationTests, enrollment, setup_config

        self.host = host
        self.enrollment = enrollment
        self.fixture = BuildHostTransportIntegrationTests(methodName="runTest")
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.path, self.run, self.activate = self.enterContext(
            transport_ssh_fixture(self.fixture.base, "build-host"))
        self.enterContext(patch.object(host, "_install_node_toolchain"))
        self.config = setup_config(is_build_server=True, username="root", harden_user=False,
                                   install_go=True, install_node=True)

    def interrupt_tools(self):
        with patch.object(self.host, "_install_node_toolchain", side_effect=RuntimeError("Node failed")):
            with self.assertRaisesRegex(RuntimeError, "Node failed"):
                self.host.configure_build_host(self.config)
        self.assertIsNotNone(self.marker()["pending"])

    def marker(self):
        return self.host._parse_marker(Path(self.host.MARKER_PATH).read_bytes())

    def test_first_install_and_refresh_retry_reach_installer_without_granting_pending_groups(self):
        from common.build_ssh_admission import managed_transport_groups

        for refresh in (False, True):
            with self.subTest(refresh=refresh):
                if refresh:
                    self.config.build_host_enrollment = self.enrollment(("alice", "bob"))
                self.interrupt_tools()
                before = self.path.read_bytes()
                prior_groups = [] if not refresh else [self.host._transport_username("alice")]
                self.assertEqual(before.count(b"bw-build-"), len(prior_groups))
                with self.assertRaisesRegex(RuntimeError, "requires reconciliation"):
                    managed_transport_groups()
                self.activate.reset_mock()
                for _ in range(2):
                    ssh.harden_ssh(self.config)
                    self.assertEqual(self.path.read_bytes(), before)
                self.activate.assert_not_called()
                self.host.configure_build_host(self.config)
                self.assertIsNone(self.marker()["pending"])
                self.assertEqual(managed_transport_groups(), sorted(
                    self.host._transport_username(name) for name in self.config.build_host_enrollment["keys"]))
                ssh.harden_ssh(self.config)

    def test_unrelated_or_changed_selection_cannot_defer_hardening(self):
        self.interrupt_tools()
        before = self.path.read_bytes()
        for changes, error in (
            ({"is_build_server": False}, "requires reconciliation"),
            ({"build_host_enrollment": None}, "requires reconciliation"),
            ({"disable_build_host": True}, "requires reconciliation"),
            ({"machine_type": "oci"}, "requires reconciliation"),
            ({"build_host_enrollment": self.enrollment(("bob",))}, "identical pending enrollment"),
        ):
            config = SimpleNamespace(**(vars(self.config) | changes))
            with self.subTest(changes=changes), self.assertRaisesRegex(RuntimeError, error):
                ssh.harden_ssh(config)
            self.assertEqual(self.path.read_bytes(), before)

    def test_modified_missing_or_proposed_admission_fails_closed(self):
        from lib.builds.protocol import encode_document

        self.host.configure_build_host(self.config)
        self.config.build_host_enrollment = self.enrollment(("alice", "bob"))
        self.interrupt_tools()
        inventory = Path(self.host.SSH_ADMISSION_PATH)
        original = inventory.read_bytes()
        marker = self.marker()
        for content, recorded in ((None, False), (b"tampered\n", False),
                                  (admission_content("build-host", [self.host._transport_username("bob")]), True)):
            with self.subTest(content=content):
                if content is None:
                    inventory.unlink()
                else:
                    inventory.write_bytes(content)
                    inventory.chmod(0o600)
                if recorded:
                    marker["files"]["ssh"] = [hashlib.sha256(content).hexdigest()]
                    Path(self.host.MARKER_PATH).write_bytes(encode_document(marker))
                with self.assertRaisesRegex(ValueError, "Unowned, missing or modified"):
                    ssh.harden_ssh(self.config)
                inventory.write_bytes(original)
                inventory.chmod(0o600)

    def test_malformed_peer_marker_and_unsafe_policy_still_reject(self):
        from common import build_target_steps as target
        from lib.builds.protocol import encode_document

        self.interrupt_tools()
        peer = self.fixture.base / "peer-marker"
        peer.write_bytes(b"{}")
        peer.chmod(0o600)
        with patch.object(target, "MARKER_PATH", str(peer)), self.assertRaises(ValueError):
            ssh.harden_ssh(self.config)
        peer.write_bytes(encode_document({"schema": 2, "state": "updating", "principals": {},
                                         "files": {}, "pending": None}))
        with patch.object(target, "MARKER_PATH", str(peer)), self.assertRaisesRegex(
                RuntimeError, "Incomplete target enrollment"):
            ssh.harden_ssh(self.config)
        original = self.path.read_text()
        for content in (None, "# operator policy\n", original.replace(
                "AllowGroups remoteusers", "AllowGroups remoteusers " + self.host._transport_username("alice"))):
            with self.subTest(content=content):
                if content is None:
                    self.path.unlink()
                else:
                    self.path.write_text(content)
                    self.path.chmod(0o600)
                with self.assertRaises((ValueError, RuntimeError)):
                    ssh.harden_ssh(self.config)
                self.path.write_text(original)
                self.path.chmod(0o600)

    def test_malformed_host_marker_and_admission_transition_cannot_defer(self):
        from lib.builds.protocol import encode_document

        self.interrupt_tools()
        marker = self.marker()
        marker_path = Path(self.host.MARKER_PATH)
        marker_path.write_bytes(b"{}")
        with self.assertRaises(ValueError):
            ssh.harden_ssh(self.config)
        content = admission_content("build-host", [self.host._transport_username("alice")])
        digest = hashlib.sha256(content).hexdigest()
        marker["files"]["ssh"] = [digest]
        marker["ssh_pending"] = {"action": "create", "sha256": digest}
        marker_path.write_bytes(encode_document(marker))
        with self.assertRaisesRegex(RuntimeError, "transition requires reconciliation"):
            ssh.harden_ssh(self.config)

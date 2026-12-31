"""Runner identity, credential transport and dedicated service boundaries."""

from __future__ import annotations

import copy
from contextlib import contextmanager, nullcontext
import fcntl
import io
import json
import os
from pathlib import Path
import shlex
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from lib import github_runner_gate as gate
from lib import github_runner_credentials as credentials
from lib import setup_common
from lib.arg_parser import create_setup_argument_parser
from lib.config import SetupConfig
from lib.github_runner_config import ACCOUNT, PROFILE, SERVICE, PAYLOAD_NAME, validate_policy
from lib.setup_payloads import PAYLOAD_NAMES, receive_payloads
from lib.system_types import get_steps_for_system_type
from plugins.post_setup import build_post_setup_steps
from web import github_runner_steps as steps


VERSION = "2.339.5"
RELEASE = (VERSION, f"https://github.com/actions/runner/releases/download/v{VERSION}/actions-runner-linux-x64-{VERSION}.tar.gz", "a" * 64)


def policy() -> dict:
    return dict(schema=1, repository="owner/repo", allowed_users=["alice"], labels=["debian-ci"], runner_version=VERSION,
                registration="registered")


def delivery(name: str) -> tuple[dict, dict]:
    repo = {"full_name": "owner/repo", "private": True}
    event = {"repository": repo, "sender": {"login": "alice", "type": "User"}, "deleted": False}
    if name == "pull_request":
        event.update(action="opened", pull_request={"user": {"login": "alice", "type": "User"},
                                                    "head": {"repo": repo}, "base": {"repo": repo}})
    env = dict(GITHUB_EVENT_NAME=name, GITHUB_REPOSITORY="owner/repo", GITHUB_SERVER_URL="https://github.com",
               GITHUB_ACTOR="alice", GITHUB_TRIGGERING_ACTOR="alice", GITHUB_RUN_ATTEMPT="1", GITHUB_RUN_ID="123")
    return event, env


def config(**overrides) -> SetupConfig:
    return SetupConfig(**(dict(host="localhost", username="operator", system_type=PROFILE,
                               machine_type="vm", ci_repository="owner/repo", ci_allowed_users=["alice"],
                               ci_labels=["debian-ci"]) | overrides))


class IdentityTests(unittest.TestCase):
    def test_organization_accepts_multiple_private_repositories_but_not_other_owners_or_cross_repo_prs(self) -> None:
        configured = policy() | dict(repository="", organization="owner", runner_group="CI")
        for name in ("push", "workflow_dispatch", "pull_request"):
            for repository in ("owner/repo", "OWNER/second", "other/repo", "owner-lookalike/repo", "owner/../repo"):
                event, env = delivery(name)
                event["repository"].update(full_name=repository, owner=dict(login=repository.split("/")[0], type="Organization"))
                env["GITHUB_REPOSITORY"] = repository
                with self.subTest(event=name, repository=repository):
                    self.assertEqual(gate.evaluate_job(configured, event, env)[0], repository in {"owner/repo", "OWNER/second"})
            event, env = delivery(name)
            event["repository"]["owner"] = dict(login="owner", type="User")
            self.assertFalse(gate.evaluate_job(configured, event, env)[0])
        event, env = delivery("pull_request")
        event = copy.deepcopy(event)
        event["repository"]["owner"] = dict(login="owner", type="Organization")
        event["pull_request"]["head"]["repo"]["full_name"] = "owner/another"
        self.assertFalse(gate.evaluate_job(configured, event, env)[0])

    def test_supported_triggers_allow_deny_missing_and_malformed(self) -> None:
        for name in ("push", "workflow_dispatch", "pull_request"):
            for identity in ("alice", "mallory", None, "alice\n"):
                with self.subTest(event=name, identity=identity):
                    event, env = delivery(name)
                    event["sender"]["login"] = identity
                    env["GITHUB_ACTOR"] = identity
                    env["GITHUB_TRIGGERING_ACTOR"] = identity
                    self.assertEqual(gate.evaluate_job(policy(), event, env)[0], identity == "alice")
            event, env = delivery(name)
            del event["sender"]
            self.assertFalse(gate.evaluate_job(policy(), event, env)[0])
            for key in ("GITHUB_ACTOR", "GITHUB_RUN_ATTEMPT", "GITHUB_REPOSITORY", "GITHUB_SERVER_URL"):
                event, env = delivery(name)
                missing = dict(env)
                missing.pop(key)
                self.assertFalse(gate.evaluate_job(policy(), event, missing)[0])

    def test_pr_author_and_sender_must_both_be_allowed_and_forks_are_denied(self) -> None:
        for author in ("mallory", None, "alice\n", 42):
            event, env = delivery("pull_request")
            event["pull_request"]["user"]["login"] = author
            self.assertFalse(gate.evaluate_job(policy(), event, env)[0])
        for side in ("head", "base"):
            event, env = delivery("pull_request")
            event = copy.deepcopy(event)
            event["pull_request"][side]["repo"]["full_name"] = "fork/repo"
            self.assertFalse(gate.evaluate_job(policy(), event, env)[0])

    def test_public_repositories_reruns_bots_unknown_events_and_spoofing_denied(self) -> None:
        for name in ("push", "workflow_dispatch", "pull_request"):
            for kind in ("public", "rerun", "bot", "sender", "triggering", "server", "repository"):
                event, env = delivery(name)
                if kind == "public":
                    event["repository"]["private"] = False
                elif kind == "rerun":
                    env["GITHUB_RUN_ATTEMPT"] = "2"
                elif kind == "bot":
                    event["sender"]["type"] = "Bot"
                elif kind == "sender":
                    event["sender"]["login"] = "mallory"
                elif kind == "triggering":
                    env["GITHUB_TRIGGERING_ACTOR"] = "mallory"
                elif kind == "server":
                    env["GITHUB_SERVER_URL"] = "https://example.com"
                else:
                    env["GITHUB_REPOSITORY"] = "other/repo"
                with self.subTest(event=name, kind=kind):
                    self.assertFalse(gate.evaluate_job(policy(), event, env)[0])
        for name in ("pull_request_target", "schedule", "workflow_run", "repository_dispatch", ""):
            event, env = delivery(name)
            self.assertFalse(gate.evaluate_job(policy(), event, env)[0])

    def test_malformed_payloads_fail_closed_without_using_commit_author(self) -> None:
        for name in ("push", "workflow_dispatch", "pull_request"):
            event, env = delivery(name)
            for malformed in (None, [], "alice", {"repository": 3}, {"repository": {"private": True, "full_name": 3}}):
                self.assertFalse(gate.evaluate_job(policy(), malformed, env)[0])
        event, env = delivery("push")
        event["sender"]["login"] = "mallory"
        event["head_commit"] = {"author": {"name": "alice", "username": "alice"}}
        self.assertFalse(gate.evaluate_job(policy(), event, env)[0])

    def test_supported_pr_actions_deleted_pushes_and_case_insensitive_identities(self) -> None:
        for action in ("opened", "reopened", "synchronize", "closed", None):
            event, env = delivery("pull_request")
            event["action"] = action
            self.assertEqual(gate.evaluate_job(policy(), event, env)[0], action in {"opened", "reopened", "synchronize"})
        for deleted in (True, None, "false"):
            event, env = delivery("push")
            event["deleted"] = deleted
            self.assertFalse(gate.evaluate_job(policy(), event, env)[0])
        event, env = delivery("workflow_dispatch")
        event["sender"]["login"] = "Alice"
        event["repository"]["full_name"] = "OWNER/REPO"
        env["GITHUB_ACTOR"] = "ALICE"
        self.assertTrue(gate.evaluate_job(policy(), event, env)[0])

    def test_preflight_rejects_untrusted_unreadable_and_special_installation_files(self) -> None:
        executables = {gate.APP + "/bin/Runner.Listener", gate.APP + "/bin/Runner.Worker"}
        files = {gate.POLICY, gate.HOOK, gate.GATE, *(gate.APP + "/" + name for name in
                 (".env", ".path", ".runner", ".credentials", ".credentials_rsaparams")), *executables}

        def metadata(path):
            mode = (stat.S_IFREG | (0o755 if path in executables else 0o644)) if path in files else stat.S_IFDIR | 0o755
            return SimpleNamespace(st_uid=0, st_mode=mode)

        for failure in ("none", "owner", "writable", "symlink", "fifo", "directory", "unreadable", "not-executable"):
            def inspect(path):
                info = metadata(path)
                if path == gate.HOOK:
                    if failure == "owner":
                        info.st_uid = 123
                    if failure == "writable":
                        info.st_mode |= 0o020
                    if failure in {"symlink", "fifo", "directory"}:
                        info.st_mode = {"symlink": stat.S_IFLNK, "fifo": stat.S_IFIFO, "directory": stat.S_IFDIR}[failure] | 0o755
                return info

            def accessible(path, access):
                self.assertTrue(access & os.R_OK)
                if path in executables:
                    self.assertTrue(access & os.X_OK)
                return not ((failure == "unreadable" and path == gate.HOOK)
                            or (failure == "not-executable" and path in executables))

            with (self.subTest(failure=failure), patch.object(gate.os, "lstat", side_effect=inspect),
                  patch.object(gate.os, "access", side_effect=accessible),
                  patch.object(gate.os.path, "lexists", return_value=False),
                  patch.object(gate, "read_json_file", return_value=policy())):
                if failure == "none":
                    self.assertEqual(gate.check_installation(), policy())
                else:
                    with self.assertRaises(ValueError):
                        gate.check_installation()

    def test_hook_kills_worker_before_even_always_canary_on_every_failure(self) -> None:
        # Real, disposable child processes qualify the shell's parent boundary;
        # no runner, account, service, network or host setup is invoked.
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            fake_gate = directory / "gate.py"
            hook = directory / "hook.sh"
            canary = directory / "workflow-step"
            worker = directory / "worker.py"
            worker.write_text("import subprocess,sys,pathlib\nsubprocess.run(['/bin/bash', sys.argv[1]])\npathlib.Path(sys.argv[2]).touch()\n")
            with patch.object(steps, "GATE", str(fake_gate)):
                hook.write_text(steps.render_hook())
            for program, denied in (("raise SystemExit(1)", True), ("raise RuntimeError('broken')", True),
                                    (None, True), ("raise SystemExit(0)", False)):
                if program is None:
                    fake_gate.unlink()
                else:
                    fake_gate.write_text(program)
                canary.unlink(missing_ok=True)
                process = subprocess.run([sys.executable, str(worker), str(hook), str(canary)],
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
                self.assertEqual(canary.exists(), not denied)
                self.assertEqual(process.returncode, -signal.SIGKILL if denied else 0)

    def test_gate_errors_and_telemetry_failure_deny_without_payload_output(self) -> None:
        event, env = delivery("workflow_dispatch")
        with (patch.object(gate, "check_installation", return_value=policy()),
              patch.dict(os.environ, env | {"GITHUB_EVENT_PATH": "/event"}, clear=True),
              patch.object(gate, "read_json_file", return_value=event),
              patch.object(gate, "record_outcome", side_effect=OSError("private details")),
              patch("sys.stdout", new_callable=io.StringIO) as output):
            self.assertEqual(gate.main(), 1)
            self.assertNotIn("private details", output.getvalue())

    def test_outcomes_are_bounded_and_do_not_contain_event_payloads(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, patch.object(gate, "OUTCOMES", temporary + "/outcomes.json"):
            for _ in range(102):
                gate.record_outcome(False, "actor-denied", "mallory", {"GITHUB_EVENT_NAME": "push", "secret": "never-store"})
            value = json.loads(Path(temporary, "outcomes.json").read_text())
            self.assertEqual(len(value), 100)
            self.assertNotIn("never-store", json.dumps(value))


class LegacyRunnerGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.unit_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        hook_dir = self.unit_dir / "hooks"
        self.enterContext(patch.object(steps, "HOOK_DIR", str(hook_dir)))
        self.instance = steps.repository_instance("owner/second")
        (hook_dir / "instances" / self.instance).mkdir(parents=True)
        self.secondary = steps.runner_paths(self.instance).service
        self.run = self.enterContext(patch.object(steps, "run"))

    def test_missing_and_coordinated_units_do_not_block(self) -> None:
        (self.unit_dir / self.secondary).write_text(steps.render_unit(steps.runner_paths(self.instance)))
        steps.reject_active_legacy_runner(unit_dir=self.unit_dir)
        self.run.assert_not_called()

    def test_reports_a_secondary_runner_when_the_default_runner_is_stopped(self) -> None:
        for service in (SERVICE, self.secondary):
            (self.unit_dir / service).write_text("[Service]\nRestart=always\n")
        self.run.side_effect = [
            subprocess.CompletedProcess([], 0, "LoadState=loaded\nActiveState=inactive\nSubState=dead\n"),
            subprocess.CompletedProcess([], 0, "LoadState=loaded\nActiveState=activating\nSubState=auto-restart\n"),
        ]
        with self.assertRaises(RuntimeError) as error:
            steps.reject_active_legacy_runner(unit_dir=self.unit_dir)
        self.assertIn(f"{self.secondary} (activating/auto-restart)", str(error.exception))
        self.assertNotIn(SERVICE, str(error.exception))
        self.run.assert_called_with(
            ["systemctl", "show", self.secondary, unittest.mock.ANY, "--no-pager"],
            check=False, capture_output=True, timeout=30,
        )

    def test_reports_stopping_runner_and_allows_stopped_runner(self) -> None:
        (self.unit_dir / SERVICE).write_text("[Service]\nRestart=always\n")
        for active, sub in (("active", "running"), ("deactivating", "stop-sigterm"),
                            ("inactive", "dead"), ("failed", "failed")):
            with self.subTest(active=active):
                self.run.return_value = subprocess.CompletedProcess(
                    [], 0, f"LoadState=loaded\nActiveState={active}\nSubState={sub}\n",
                )
                if active in {"inactive", "failed"}:
                    steps.reject_active_legacy_runner(unit_dir=self.unit_dir)
                else:
                    with self.assertRaises(RuntimeError) as error:
                        steps.reject_active_legacy_runner(unit_dir=self.unit_dir)
                    self.assertIn(f"{SERVICE} ({active}/{sub})", str(error.exception))

    def test_query_failure_and_incomplete_states_refuse_with_unit_name(self) -> None:
        (self.unit_dir / SERVICE).write_text("[Service]\nRestart=always\n")
        for result, message in (
            (subprocess.CompletedProcess([], 4, ""), f"Could not query systemd for legacy GitHub runner {SERVICE} (exit 4)"),
            (subprocess.CompletedProcess([], 0, "LoadState=loaded\n"), "LoadState=loaded, ActiveState=unknown"),
            (TimeoutError("private diagnostics"), f"Could not query systemd for legacy GitHub runner {SERVICE}"),
        ):
            with self.subTest(message=message):
                self.run.side_effect = [result]
                with self.assertRaises(RuntimeError) as error:
                    steps.reject_active_legacy_runner(unit_dir=self.unit_dir)
                self.assertIn(SERVICE, str(error.exception))
                self.assertIn(message, str(error.exception))

    def legacy_listener(self, service=SERVICE) -> tuple[Path, Path, dict]:
        hook = Path(steps.HOOK_DIR, "job-started.sh")
        hook.write_text(steps.render_hook())
        hook.chmod(0o755)
        self.enterContext(patch.object(steps, "HOOK", str(hook)))
        (self.unit_dir / service).write_text(f"[Service]\nEnvironment=ACTIONS_RUNNER_HOOK_JOB_STARTED={hook}\n")
        data = self.unit_dir / "data"
        data.mkdir(exist_ok=True)
        data.chmod(0o755)
        queue = data / "queue.lock"
        queue.touch(mode=0o600)
        self.enterContext(patch.object(steps, "DATA", str(data)))
        self.enterContext(patch.object(steps.pwd, "getpwnam", return_value=SimpleNamespace(
            pw_uid=os.geteuid(), pw_gid=os.getegid(),
        )))
        real_fstat = os.fstat
        protected = {data.stat().st_ino, hook.stat().st_ino}

        def fstat(descriptor):
            info = real_fstat(descriptor)
            if info.st_ino in protected:
                return SimpleNamespace(st_uid=0, st_mode=info.st_mode, st_nlink=info.st_nlink, st_gid=info.st_gid)
            return info

        self.enterContext(patch.object(steps.os, "fstat", side_effect=fstat))
        cgroup_root = self.unit_dir / "cgroups"
        cgroup = cgroup_root / "system.slice" / service
        cgroup.mkdir(parents=True)
        procs = cgroup / "cgroup.procs"
        procs.write_text("123\n")
        self.enterContext(patch.object(steps, "_CGROUP_ROOT", cgroup_root))
        self.enterContext(patch.object(steps.os, "readlink", return_value=steps.APP + "/bin/Runner.Listener"))
        state = dict(LoadState="loaded", ActiveState="active", SubState="running", MainPID="123",
                     ControlGroup=f"/system.slice/{service}", ReadWritePaths=f"{data} {queue}",
                     KillMode="control-group", FragmentPath=str(self.unit_dir / service),
                     DropInPaths="", NeedDaemonReload="no")
        return queue, procs, state

    def test_waits_for_legacy_lock_and_worker_then_stops_under_lock(self) -> None:
        queue, procs, state = self.legacy_listener()
        procs.write_text("123\n124\n")
        waits = []

        with queue.open("rb") as job:
            fcntl.flock(job, fcntl.LOCK_EX | fcntl.LOCK_NB)

            def wait(seconds):
                waits.append(seconds)
                if len(waits) == 1:
                    fcntl.flock(job, fcntl.LOCK_UN)
                else:
                    # A worker that has reached the cgroup before taking the
                    # lock can still admit its work while setup is waiting.
                    fcntl.flock(job, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    procs.write_text("123\n")
                    fcntl.flock(job, fcntl.LOCK_UN)

            def systemctl(command, **_options):
                if command[1] == "stop":
                    self.assertEqual(command, ["systemctl", "stop", SERVICE])
                    self.assertEqual(waits, [1, 1])
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(job, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    state.update(ActiveState="inactive", SubState="dead", MainPID="0")
                return subprocess.CompletedProcess(command, 0, "\n".join(f"{key}={val}" for key, val in state.items()))

            self.run.side_effect = systemctl
            with patch.object(steps.time, "sleep", side_effect=wait), patch("sys.stdout", new_callable=io.StringIO):
                steps.reject_active_legacy_runner(stop_idle=True, unit_dir=self.unit_dir)
            self.assertEqual(state["ActiveState"], "inactive")
            fcntl.flock(job, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_refuses_unverified_or_still_busy_listener_without_stopping(self) -> None:
        queue, _procs, state = self.legacy_listener()

        def systemctl(command, **_options):
            self.assertEqual(command[1], "show")
            return subprocess.CompletedProcess(command, 0, "\n".join(f"{key}={val}" for key, val in state.items()))

        self.run.side_effect = systemctl
        with patch.dict(state, ReadWritePaths=steps.DATA), self.assertRaisesRegex(RuntimeError, "Cannot verify job locking"):
            steps.reject_active_legacy_runner(stop_idle=True, unit_dir=self.unit_dir)
        with patch.dict(state, DropInPaths="/etc/systemd/system/custom.conf"), self.assertRaisesRegex(RuntimeError, "Cannot verify job locking"):
            steps.reject_active_legacy_runner(stop_idle=True, unit_dir=self.unit_dir)
        with queue.open("rb") as job, patch("lib.builds.coordinator.WAIT_SECONDS", 0):
            fcntl.flock(job, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(RuntimeError, "still busy"):
                steps.reject_active_legacy_runner(stop_idle=True, unit_dir=self.unit_dir)


class ConfigurationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch("lib.builds.coordinator.ensure_coordinator"))
        self.enterContext(patch("lib.builds.coordinator.maintenance", side_effect=nullcontext))
        self.enterContext(patch.object(steps, "reject_active_legacy_runner"))

    def test_setup_holds_shared_maintenance_during_runner_publication(self) -> None:
        events = []

        @contextmanager
        def maintenance():
            events.append("drained")
            yield
            events.append("released")

        with patch.object(steps, "is_dry_run", return_value=False), \
             patch.object(steps, "check_runner_platform"), \
             patch("lib.builds.coordinator.ensure_coordinator", side_effect=lambda: events.append("ensure")), \
             patch("lib.builds.coordinator.maintenance", side_effect=maintenance), \
             patch.object(steps, "configure_maintenance_timer", return_value=True) as timer, \
             patch.object(steps, "_setup_github_runner", side_effect=lambda _: events.append("publish")):
            steps.setup_github_runner(config())
        self.assertEqual(timer.call_args.kwargs["randomized_delay"], "2h")
        self.assertEqual(events, ["ensure", "drained", "publish", "released"])

    def test_only_setup_may_inspect_an_older_policy_and_never_downgrade(self) -> None:
        old = policy() | {"runner_version": "2.338.0"}
        self.assertEqual(validate_policy(old, allow_outdated=True), old)
        with self.assertRaisesRegex(ValueError, "predates the supported minimum"):
            validate_policy(old)
        for version in (None, 42, "", "2.338", "2.338.0-rc.1", "2.338.0\n", "02.338.0", "99999.0.0"):
            with self.subTest(version=version), self.assertRaises(ValueError):
                validate_policy(policy() | {"runner_version": version}, allow_outdated=True)

    def test_outdated_inspection_keeps_ownership_checks_and_cannot_admit_jobs(self) -> None:
        old = policy() | {"runner_version": "2.338.0"}
        with patch.object(gate, "read_json_file", return_value=old), \
                patch.object(gate.os.path, "lexists", return_value=False), \
                patch.object(gate.os, "lstat", return_value=SimpleNamespace(st_uid=123, st_mode=stat.S_IFREG | 0o644)) as inspect:
            with self.assertRaisesRegex(ValueError, "writable"):
                gate.check_installation(require_registration=False, allow_outdated=True)
            inspect.assert_called_once()
            inspect.reset_mock()
            with self.assertRaises(ValueError):
                gate.check_installation()
            inspect.assert_not_called()
            with self.assertRaises(ValueError):
                gate.check_installation(allow_outdated=True)
        event, env = delivery("workflow_dispatch")
        with self.assertRaises(ValueError):
            gate.evaluate_job(old, event, env)

    def test_unfinished_release_journal_blocks_runner_startup_and_setup_inspection(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, patch.object(gate, "HOOK_DIR", temporary), \
                patch.object(gate, "read_json_file", return_value=policy()):
            Path(temporary, "release-recovery.json").write_text("{}")
            for options in ({}, {"starting_listener": True}, {"require_registration": False, "allow_outdated": True}):
                with self.subTest(options=options), self.assertRaisesRegex(ValueError, "release recovery"):
                    gate.check_installation(**options)

    def test_release_activation_allows_only_the_listener_to_check_files(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, patch.object(gate, "HOOK_DIR", temporary), \
                patch.object(gate, "read_json_file", return_value=policy()):
            Path(temporary, gate.RELEASE_ACTIVATION).write_text("{}")
            with self.assertRaisesRegex(ValueError, "release recovery"):
                gate.check_installation()
            with patch.object(gate.os, "lstat", side_effect=OSError("reached protected path checks")), \
                    self.assertRaisesRegex(OSError, "protected path checks"):
                gate.check_installation(starting_listener=True)

    def test_gh_registration_is_controller_only_mutually_exclusive_and_not_replayed(self) -> None:
        parser = create_setup_argument_parser("Controller test")
        argv = ["localhost", "operator", "--ci-repository", "owner/repo", "--ci-allowed-user", "alice"]
        original = SetupConfig.from_args(parser.parse_args([*argv, "--ci-register-with-gh"]), PROFILE)
        self.assertTrue(original.ci_register_with_gh)
        self.assertNotIn("ci_register_with_gh", original.to_dict())
        self.assertNotIn("--ci-register-with-gh", " ".join(original.to_setup_command()))
        self.assertNotIn("--ci-register-with-gh", " ".join(original.to_remote_args()))
        restored = SetupConfig.from_dict("localhost", PROFILE, original.to_dict() | {"ci_register_with_gh": True})
        self.assertFalse(restored.ci_register_with_gh)
        with patch("sys.stderr", new_callable=io.StringIO), self.assertRaises(SystemExit):
            parser.parse_args([*argv, "--ci-register-with-gh", "--ci-registration-token-file", "/private/token"])
        for fields in (dict(ci_register_with_gh="yes"),
                       dict(ci_register_with_gh=True, ci_registration_token_file="/private/token"),
                       dict(system_type="server_lite", ci_repository="", ci_allowed_users=None,
                            ci_labels=None, ci_register_with_gh=True)):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                config(**fields)

    def test_organization_scope_round_trips_and_rejects_ambiguous_or_invalid_scope(self) -> None:
        original = config(ci_repository="", ci_organization="owner", ci_runner_group="Private CI")
        parser = create_setup_argument_parser("Remote test", for_remote=True)
        args = parser.parse_args(shlex.split(" ".join(original.to_remote_args())))
        args.host = "localhost"
        remote = SetupConfig.from_args(args, PROFILE)
        saved = SetupConfig.from_dict("localhost", PROFILE, original.to_dict())
        for restored in (remote, saved):
            self.assertEqual(restored.ci_organization, "owner")
            self.assertEqual(restored.ci_runner_group, "Private CI")
        self.assertIn("--ci-organization owner", original.to_setup_command())
        for fields in (dict(ci_repository=""), dict(ci_organization="owner"), dict(ci_runner_group="CI"),
                       dict(ci_repository="", ci_organization="bad/org"),
                       dict(ci_repository="", ci_organization="owner", ci_runner_group="bad\ngroup")):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                config(**fields)
        legacy = policy()
        del legacy["registration"]
        self.assertEqual(validate_policy(legacy), policy())

    def test_public_values_round_trip_but_one_shot_token_does_not(self) -> None:
        original = config(ci_registration_token_file="/private/token", ci_registration_payload=True)
        self.assertNotIn("/private/token", repr(original))
        saved = original.to_dict()
        self.assertNotIn("ci_registration_token_file", saved)
        self.assertNotIn("ci_registration_payload", saved)
        restored = SetupConfig.from_dict("localhost", PROFILE, saved)
        self.assertEqual(restored.ci_allowed_users, ["alice"])
        self.assertIsNone(restored.ci_registration_token_file)
        tokens = shlex.split(" ".join(original.to_remote_args()))
        self.assertIn("--ci-registration-payload", tokens)
        self.assertNotIn("/private/token", tokens)
        parser = create_setup_argument_parser("Remote test", for_remote=True)
        args = parser.parse_args(tokens)
        args.host = "localhost"
        remote = SetupConfig.from_args(args, PROFILE)
        self.assertEqual(remote.ci_repository, original.ci_repository)
        self.assertEqual(remote.ci_labels, original.ci_labels)
        self.assertTrue(remote.ci_registration_payload)
        self.assertNotIn("registration", " ".join(original.to_setup_command()))

    def test_invalid_policy_and_profile_inputs_rejected(self) -> None:
        for fields in ({"ci_repository": "https://github.com/owner/repo"}, {"ci_repository": "owner/.."},
                       {"ci_allowed_users": []}, {"ci_allowed_users": ["alice\n"]},
                       {"ci_labels": ["bad\nlabel"]}, {"machine_type": "wsl"},
                       {"username": ACCOUNT}, {"system_type": "server_lite"},
                       {"enable_webhook_builds": True}, {"agent_tools": ["codex"]}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                config(**fields)

    def test_dedicated_profile_rejects_unrelated_post_setup_work(self) -> None:
        for fields in ({"deploy_specs": [["example.test", "https://example.test/repo.git"]]},
                       {"enable_cloudflare": True}, {"enable_samba": True}, {"smb_mounts": [["fixture"]]},
                       {"sync_specs": [["fixture"]]}, {"backup_specs": [["fixture"]]}, {"scrub_specs": [["fixture"]]},
                       {"gogs": ["example.test"]}, {"antistatic_server": "example.test"},
                       {"maintenance_agent": True},
                       {"maintenance_agent": False}, {"maintenance_agent_interval": 60},
                       {"custom_steps": "reconcile_samba_shares"}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                config(**fields)

    def test_profile_avoids_docker_and_unrelated_services_and_can_include_panel(self) -> None:
        runner = config(web_panel_port=8080, enable_ssl=True, ssl_email="operator@example.test",
                        access_sources=["192.0.2.0/24"])
        functions = [function.__name__ for _, function in
                     get_steps_for_system_type(runner) + build_post_setup_steps(runner, lambda *_: ("", ""))]
        self.assertEqual(functions[:4], [
            "check_runner_platform", "ensure_sudo_installed", "create_remoteusers_group", "setup_user",
        ])
        self.assertEqual(functions[-4:], [
            "setup_github_runner", "configure_privilege_broker", "configure_web_panel",
            "configure_web_certificate_renewal",
        ])
        self.assertEqual(build_post_setup_steps(config(), lambda *_: ("", "")), [])
        for step in ("configure_firewall", "harden_ssh", "configure_security_monitor",
                     "configure_auto_updates", "configure_fail2ban"):
            self.assertLess(functions.index(step), functions.index("setup_github_runner"))
        self.assertNotIn("configure_maintenance_agent", functions)
        other = SetupConfig(host="localhost", username="operator", system_type="server_lite", web_panel_port=8080)
        self.assertIn("configure_maintenance_agent", [function.__name__ for _, function in
                      build_post_setup_steps(other, lambda *_: ("", ""))])
        unit = steps.render_unit()
        for required in (f"User={ACCOUNT}", "NoNewPrivileges=yes", "ProtectSystem=strict", "WantedBy=multi-user.target"):
            self.assertIn(required, unit)
        self.assertNotIn("docker", unit.lower())

    def test_platform_and_dry_run_do_not_mutate(self) -> None:
        with (patch.object(steps, "read_os_release", return_value={"ID": "debian", "VERSION_ID": "13"}),
              patch.object(steps.platform, "machine", return_value="x86_64"),
              patch.object(steps, "is_dry_run", return_value=True), patch.object(steps, "run") as run,
              patch.object(steps, "_download_release") as download):
            steps.setup_github_runner(config())
            run.assert_not_called()
            download.assert_not_called()
        with patch.object(steps, "read_os_release", return_value={"ID": "ubuntu", "VERSION_ID": "24.04"}):
            with self.assertRaises(ValueError):
                steps.check_runner_platform(config())

    def test_private_token_staging_rejects_links_permissions_and_oversize(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary, "source")
            token = b"A" * 40
            source.write_bytes(token)
            source.chmod(0o600)
            target = Path(temporary, PAYLOAD_NAME)
            steps.stage_registration_token(str(source), str(target))
            self.assertEqual((target / "token").read_bytes(), token)
            self.assertEqual((target / "token").stat().st_mode & 0o777, 0o600)
            source.chmod(0o644)
            with self.assertRaises(ValueError):
                steps._private_token(str(source))
            source.chmod(0o600)
            source.write_bytes(b"A" * 5000)
            with self.assertRaises(ValueError):
                steps._private_token(str(source))
            link = Path(temporary, "link")
            link.symlink_to(source)
            with self.assertRaises(OSError):
                steps._private_token(str(link))

    def test_private_payload_receiver_supports_runner_token(self) -> None:
        self.assertIn(PAYLOAD_NAME, PAYLOAD_NAMES)
        with tempfile.TemporaryDirectory() as temporary:
            data = io.BytesIO()
            with tarfile.open(fileobj=data, mode="w:gz") as archive:
                member = tarfile.TarInfo(PAYLOAD_NAME + "/token")
                member.size = 40
                archive.addfile(member, io.BytesIO(b"A" * 40))
            data.seek(0)
            receive_payloads(data, temporary)
            target = Path(temporary, PAYLOAD_NAME, "token")
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)

    def test_archive_rejects_symlinks_and_traversal(self) -> None:
        for name, kind in (("../escape", tarfile.REGTYPE), ("linked", tarfile.SYMTYPE)):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temporary:
                archive = Path(temporary, "runner.tar.gz")
                with tarfile.open(archive, "w:gz") as output:
                    member = tarfile.TarInfo(name)
                    member.type = kind
                    member.linkname = "/etc/passwd" if kind == tarfile.SYMTYPE else ""
                    output.addfile(member)
                with self.assertRaises(ValueError):
                    steps._extract_release(archive, Path(temporary, "app"))

    def test_archive_preserves_safe_node_links_after_extracting_files(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            archive = Path(temporary, "runner.tar.gz")
            with tarfile.open(archive, "w:gz") as output:
                member = tarfile.TarInfo(".")
                member.type = tarfile.DIRTYPE
                output.addfile(member)
                link = tarfile.TarInfo("bin/npm")
                link.type = tarfile.SYMTYPE
                link.linkname = "../lib/npm.js"
                output.addfile(link)
                script = tarfile.TarInfo("lib/npm.js")
                script.size = 4
                output.addfile(script, io.BytesIO(b"code"))
                directory = tarfile.TarInfo("bin")
                directory.type = tarfile.DIRTYPE
                output.addfile(directory)
            destination = Path(temporary, "app")
            steps._extract_release(archive, destination)
            self.assertTrue((destination / "bin/npm").is_symlink())
            self.assertEqual((destination / "bin/npm").read_bytes(), b"code")

    def test_registration_uses_environment_and_preserves_only_generated_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            application = Path(temporary, "app")
            application.mkdir()
            account = SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid())
            token = b"A" * 40
            factory = tempfile.TemporaryDirectory

            def register(_command, **kwargs):
                self.assertEqual(_command[0], "/usr/sbin/runuser")
                self.assertEqual(kwargs["env"]["PATH"], "/usr/bin:/bin")
                self.assertNotIn(token.decode(), shlex.join(_command))
                self.assertEqual(kwargs["env"]["ACTIONS_RUNNER_INPUT_TOKEN"], token.decode())
                self.assertIn("--disableupdate", _command)
                self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
                self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
                for name in (".runner", ".credentials", ".credentials_rsaparams"):
                    Path(kwargs["cwd"], name).write_bytes(b"generated")
                return subprocess.CompletedProcess(_command, 0)

            with (patch.object(steps, "DATA", temporary), patch.object(steps.shutil, "copytree"),
                  patch.object(steps.tempfile, "TemporaryDirectory", wraps=tempfile.TemporaryDirectory) as temp,
                  patch.object(steps.os, "chown"), patch.object(steps, "write_bytes_atomic") as write,
                  patch.object(steps, "run", side_effect=register)):
                # Keep volatile diagnostic fixtures inside our test directory.
                temp.side_effect = lambda **kwargs: factory(**(kwargs | {"dir": temporary}))
                steps._register(application, policy(), token, account)
            self.assertEqual(write.call_count, 3)
            self.assertTrue(all(call.kwargs["mode"] == 0o640 for call in write.call_args_list))
            self.assertTrue(all(call.kwargs["uid"] == 0 for call in write.call_args_list))

    def test_organization_registration_sets_group_and_validates_all_credentials_before_publishing(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            application = Path(temporary, "app")
            application.mkdir()
            account = SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid())
            configured = policy() | dict(repository="", organization="owner", runner_group="Private CI")
            factory = tempfile.TemporaryDirectory

            def register(command, **kwargs):
                self.assertEqual(command[command.index("--url") + 1], "https://github.com/owner")
                self.assertEqual(command[command.index("--runnergroup") + 1], "Private CI")
                self.assertIn("--replace", command)
                self.assertTrue(Path(kwargs["cwd"], "_diag").is_symlink())
                for name in (".runner", ".credentials", ".credentials_rsaparams"):
                    Path(kwargs["cwd"], name).write_bytes(b"generated" if name != ".credentials_rsaparams" else b"")
                return subprocess.CompletedProcess(command, 0)

            with (patch.object(steps, "DATA", temporary), patch.object(steps.shutil, "copytree"),
                  patch.object(steps.tempfile, "TemporaryDirectory", side_effect=lambda **kwargs: factory(**(kwargs | {"dir": temporary}))),
                  patch.object(steps.os, "chown"), patch.object(steps, "write_bytes_atomic") as write,
                  patch.object(steps, "run", side_effect=register)):
                with self.assertRaisesRegex(steps.RunnerRegistrationError, "complete credentials"):
                    steps._register(application, configured, b"A" * 40, account)
            write.assert_not_called()
            self.assertEqual(list(Path(temporary).iterdir()), [application])

    def test_registration_failure_suppresses_vendor_output(self) -> None:
        failures = (
            (subprocess.CompletedProcess([], 1, stderr="sensitive token"), "configure"),
            (FileNotFoundError("sensitive token"), "start"),
            (PermissionError("sensitive token"), "start"),
            (TimeoutError("sensitive token"), "timeout"),
            (subprocess.TimeoutExpired([], 180, stderr="sensitive token"), "timeout"),
            (subprocess.CompletedProcess([], 0), "credentials"),
        )
        for failure, code in failures:
            with self.subTest(code=code, failure=type(failure).__name__), tempfile.TemporaryDirectory() as temporary:
                factory = tempfile.TemporaryDirectory
                with (patch.object(steps, "DATA", temporary), patch.object(steps.shutil, "copytree"),
                      patch.object(steps.tempfile, "TemporaryDirectory", side_effect=lambda **kwargs: factory(**(kwargs | {"dir": temporary}))),
                      patch.object(steps.os, "chown"), patch.object(steps, "run") as run):
                    if isinstance(failure, Exception):
                        run.side_effect = failure
                    else:
                        run.return_value = failure
                    with self.assertRaises(steps.RunnerRegistrationError) as error:
                        steps._register(Path(temporary), policy(), b"A" * 40,
                                        SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid()))
                self.assertEqual(error.exception.code, code)
                self.assertNotIn("sensitive", str(error.exception))

    def test_allowlist_reconfigure_stops_listener_and_needs_no_token(self) -> None:
        with (patch.object(steps, "check_runner_platform"), patch.object(steps, "is_dry_run", return_value=False),
              patch.object(steps, "missing_packages", return_value=[]),
              patch.object(steps, "_latest_runner_release", return_value=RELEASE),
              patch.object(steps, "configure_maintenance_timer", return_value=True),
              patch.object(steps, "runner_lock", side_effect=nullcontext), patch.object(gate, "check_installation"),
              patch.object(steps, "check_directory_path"), patch.object(steps, "read_json_file", return_value=policy()),
              patch.object(steps, "_account", return_value=SimpleNamespace(pw_uid=123, pw_gid=123)),
              patch.object(steps, "_directory"), patch.object(steps, "_prepare_queue"), patch.object(steps, "run") as run,
              patch.object(steps, "write_text_atomic"), patch.object(steps, "write_json_atomic") as write,
              patch.object(steps, "replace_units") as units, patch.object(steps, "_register") as register):
            steps.setup_github_runner(config(ci_repository="OWNER/REPO", ci_allowed_users=["bob"]))
            register.assert_not_called()
            self.assertIn(unittest.mock.call(["systemctl", "stop", SERVICE], timeout=120), run.call_args_list)
            self.assertEqual(write.call_args.args[1]["allowed_users"], ["bob"])
            units.assert_called_once()

    def test_installed_runner_dependencies_skip_apt_update_and_install(self) -> None:
        with (patch.object(steps, "check_runner_platform"), patch.object(steps, "is_dry_run", return_value=False),
              patch.object(steps, "_latest_runner_release", return_value=RELEASE),
              patch.object(steps, "configure_maintenance_timer", return_value=True),
              patch.object(steps, "runner_lock", side_effect=nullcontext), patch.object(gate, "check_installation"),
              patch.object(steps, "check_directory_path"), patch.object(steps, "read_json_file", return_value=policy()),
              patch.object(steps, "_account", return_value=SimpleNamespace(pw_uid=123, pw_gid=123)),
              patch.object(steps, "_directory"), patch.object(steps, "_prepare_queue"),
              patch.object(steps, "missing_packages", return_value=[]),
              patch.object(steps, "run") as run,
              patch.object(steps, "write_text_atomic"), patch.object(steps, "write_json_atomic"),
              patch.object(steps, "replace_units")):
            steps.setup_github_runner(config(ci_repository="OWNER/REPO", ci_allowed_users=["bob"]))
        self.assertFalse(any(call.args[0][0] == "apt-get" for call in run.call_args_list))

    def test_account_rejects_root_or_shared_primary_group_and_extra_groups(self) -> None:
        for uid, gid, group, groups in ((0, 123, ACCOUNT, [123]), (123, 0, "root", [0]),
                                       (123, 123, "shared", [123]), (123, 123, ACCOUNT, [123, 456]),
                                       (123, 123, ACCOUNT, [123])):
            account = SimpleNamespace(pw_uid=uid, pw_gid=gid, pw_dir=steps.HOME, pw_shell="/usr/sbin/nologin")
            with (self.subTest(uid=uid, gid=gid, group=group, groups=groups),
                  patch.object(steps.pwd, "getpwnam", return_value=account),
                  patch.object(steps.grp, "getgrgid", return_value=SimpleNamespace(gr_name=group)),
                  patch.object(steps.os, "getgrouplist", return_value=groups), patch.object(steps, "run") as run):
                if uid == 123 and gid == 123 and group == ACCOUNT and groups == [123]:
                    self.assertIs(steps._account(), account)
                else:
                    with self.assertRaises(ValueError):
                        steps._account()
                run.assert_not_called()


class ControllerCredentialTests(unittest.TestCase):
    def test_gh_uses_selected_scope_and_keeps_api_credentials_and_diagnostics_local(self) -> None:
        for organization in (False, True):
            configured = config(ci_register_with_gh=True)
            if organization:
                configured.ci_repository, configured.ci_organization = "", "owner"
            with (self.subTest(organization=organization), tempfile.TemporaryDirectory() as temporary,
                  patch.object(credentials.shutil, "which", return_value="/usr/bin/gh"),
                  patch.dict(os.environ, {"GH_HOST": "other.example", "GH_DEBUG": "api", "GH_TOKEN": "local-api-secret"}),
                  patch.object(credentials.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b"A" * 40 + b"\n")) as run,
                  patch("sys.stdout", new_callable=io.StringIO) as output):
                target = Path(temporary, PAYLOAD_NAME)
                self.assertTrue(credentials.prepare_registration_payload(configured, str(target)))
                scope = "orgs/owner" if organization else "repos/owner/repo"
                self.assertEqual(run.call_args.args[0], ["/usr/bin/gh", "api", "--hostname", "github.com", "--method", "POST",
                                                       f"{scope}/actions/runners/registration-token", "--jq", ".token"])
                options = run.call_args.kwargs
                self.assertEqual(options["env"]["GH_TOKEN"], "local-api-secret")
                self.assertEqual(options["env"]["GH_DEBUG"], "")
                self.assertEqual(options["env"]["GH_PROMPT_DISABLED"], "1")
                self.assertEqual(options["stdin"], subprocess.DEVNULL)
                self.assertEqual(options["stderr"], subprocess.PIPE)
                self.assertEqual(options["stdout"], subprocess.PIPE)
                self.assertEqual(options["timeout"], 30)
                self.assertEqual(target.stat().st_mode & 0o777, 0o700)
                self.assertEqual((target / "token").stat().st_mode & 0o777, 0o600)
                self.assertEqual((target / "token").read_bytes(), b"A" * 40)
                self.assertEqual(list(target.iterdir()), [target / "token"])
                self.assertNotIn("local-api-secret", output.getvalue())
                self.assertNotIn("A" * 40, output.getvalue())

    def test_gh_failures_are_sanitized_and_publish_no_payload(self) -> None:
        failures = [
            subprocess.CompletedProcess([], 1, b"secret-output", b"secret-error"),
            subprocess.CompletedProcess([], 0, b"ghp_" + b"A" * 40),
            subprocess.CompletedProcess([], 0, b"null\n"),
            subprocess.CompletedProcess([], 0, b"A" * 4097),
            subprocess.TimeoutExpired(["gh"], 30, output=b"secret-output", stderr=b"secret-error"),
            OSError("secret-error"),
        ]
        with patch.object(credentials.shutil, "which", return_value=None):
            with self.assertRaisesRegex(ValueError, "Install GitHub CLI"):
                credentials.prepare_registration_payload(config(ci_register_with_gh=True), "/unused")
        for failure in failures:
            with (self.subTest(failure=type(failure).__name__), tempfile.TemporaryDirectory() as temporary,
                  patch.object(credentials.shutil, "which", return_value="/usr/bin/gh"),
                  patch.object(credentials.subprocess, "run") as run):
                if isinstance(failure, Exception):
                    run.side_effect = failure
                else:
                    run.return_value = failure
                with self.assertRaises(ValueError) as error:
                    credentials.prepare_registration_payload(config(ci_register_with_gh=True), str(Path(temporary, PAYLOAD_NAME)))
                self.assertNotIn("secret-", str(error.exception))
                self.assertEqual(list(Path(temporary).iterdir()), [])

    def test_gh_denials_explain_scope_permissions_and_environment_token_precedence(self) -> None:
        for organization, environment, status in (
            (False, {}, "403"), (True, {}, "403"),
            (False, {}, "404"), (True, {}, "404"),
            (True, {"GH_TOKEN": "secret-env", "GITHUB_TOKEN": "secret-other"}, "403"),
            (True, {"GITHUB_TOKEN": "secret-env"}, "403"),
        ):
            configured = config(ci_register_with_gh=True)
            if organization:
                configured.ci_repository, configured.ci_organization = "", "owner"
            with (self.subTest(organization=organization, variables=list(environment), status=status),
                  tempfile.TemporaryDirectory() as temporary,
                  patch.dict(os.environ, environment, clear=True),
                  patch.object(credentials.shutil, "which", return_value="/usr/bin/gh"),
                  patch.object(credentials.subprocess, "run", return_value=subprocess.CompletedProcess(
                      [], 1, b"secret-output", f"secret-error (HTTP {status})".encode())),
                  self.assertRaises(ValueError) as error):
                credentials.prepare_registration_payload(configured, str(Path(temporary, PAYLOAD_NAME)))
            message = str(error.exception)
            self.assertIn(f"(HTTP {status})", message)
            self.assertIn("organization owner" if organization else "repository owner/repo", message)
            self.assertIn("gh auth status --hostname github.com", message)
            self.assertIn("--ci-registration-token-file PATH", message)
            self.assertNotIn("secret-", message)
            if organization and status == "404":
                self.assertIn("--ci-repository owner/REPO", message)
                self.assertIn("remove --ci-runner-group", message)
                self.assertIn("If this is an organization", message)
            else:
                self.assertNotIn("personal account", message)
            if environment:
                variable = "GH_TOKEN" if "GH_TOKEN" in environment else "GITHUB_TOKEN"
                self.assertIn(f"{variable} overrides gh's saved login", message)
                self.assertIn("unset GH_TOKEN and GITHUB_TOKEN", message)
                self.assertNotIn("gh auth refresh", message)
            else:
                scope = "admin:org" if organization else "repo"
                self.assertIn(f"gh auth refresh --hostname github.com --scopes {scope}", message)
            if not organization:
                self.assertNotIn("admin:org", message)

    def test_token_file_and_pending_paths_need_no_gh_and_dry_run_makes_no_request(self) -> None:
        with (tempfile.TemporaryDirectory() as temporary, patch.object(credentials.subprocess, "run") as run,
              patch.object(credentials.shutil, "which") as which):
            self.assertFalse(credentials.prepare_registration_payload(config(), str(Path(temporary, "pending"))))
            for fields in (dict(ci_register_with_gh=True), dict(ci_registration_token_file="/missing")):
                self.assertFalse(credentials.prepare_registration_payload(config(dry_run=True, **fields), str(Path(temporary, "dry"))))
            source = Path(temporary, "source")
            source.write_bytes(b"A" * 40)
            source.chmod(0o600)
            target = Path(temporary, PAYLOAD_NAME)
            self.assertTrue(credentials.prepare_registration_payload(config(ci_registration_token_file=str(source)), str(target)))
            self.assertEqual((target / "token").read_bytes(), source.read_bytes())
            self.assertTrue(source.exists())
            self.assertFalse(Path(temporary, "dry").exists())
            run.assert_not_called()
            which.assert_not_called()

    def test_setup_stages_gh_token_and_cleans_controller_build_after_success_or_failure(self) -> None:
        for outcome in ("success", "denied", "timeout", "invalid-token", "unsafe-file", "linked-file"):
            with (self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as temporary,
                  patch.object(setup_common, "resource_lock", side_effect=lambda *_: nullcontext()),
                  patch.object(setup_common, "copy_project_files"),
                  patch("lib.setup_releases.stage_release_pages") as stage_releases,
                  patch.dict(os.environ, GH_TOKEN="private-token", GITHUB_TOKEN="other-token"),
                  patch.object(setup_common, "get_ssh_control_path", return_value=None),
                  patch.object(setup_common, "ensure_remote_sudo", return_value=True),
                  patch.object(credentials.shutil, "which", return_value="/usr/bin/gh"),
                  patch.object(credentials.subprocess, "run", return_value=subprocess.CompletedProcess(
                      [], int(outcome == "denied"), b"secret-output" if outcome == "invalid-token" else b"A" * 40,
                      b"secret-error (HTTP 403)")) as gh,
                  patch("sys.stdout", new_callable=io.StringIO) as output,
                  patch("sys.stderr", new_callable=io.StringIO) as errors,
                  patch.object(setup_common, "run_streamed", return_value=0) as stream):
                configured = config(host="ci.example.test", ci_register_with_gh=True)
                if outcome == "timeout":
                    gh.side_effect = subprocess.TimeoutExpired(["gh"], 30, output=b"secret-output", stderr=b"secret-error")
                if outcome in {"unsafe-file", "linked-file"}:
                    source = Path(temporary, "source")
                    source.write_bytes(b"A" * 40)
                    source.chmod(0o644 if outcome == "unsafe-file" else 0o600)
                    if outcome == "linked-file":
                        link = Path(temporary, "link")
                        link.symlink_to(source)
                        source = link
                    configured.ci_register_with_gh = False
                    configured.ci_registration_token_file = str(source)
                build = Path(temporary, "build")
                build.mkdir()

                def archive(source, *, exclude_payloads):
                    self.assertTrue(exclude_payloads)
                    if outcome == "success":
                        self.assertEqual(Path(source, PAYLOAD_NAME, "token").read_bytes(), b"A" * 40)
                    arguments = json.loads(Path(source, setup_common.REMOTE_ARGS_FILENAME).read_text())
                    self.assertEqual("--ci-registration-payload" in arguments, outcome == "success")
                    self.assertNotIn("--ci-register-with-gh", arguments)
                    self.assertNotIn("A" * 40, str(arguments))
                    return b"runtime"

                with (patch.object(setup_common.tempfile, "mkdtemp", return_value=str(build)),
                      patch.object(setup_common, "create_tar_from_dir", side_effect=archive)):
                    self.assertEqual(setup_common.run_remote_setup(configured), 0)
                    stage_releases.assert_called_once_with(configured, build)
                    stream.assert_called_once()
                    self.assertNotIn("GH_TOKEN", stream.call_args.kwargs["env"])
                    self.assertNotIn("GITHUB_TOKEN", stream.call_args.kwargs["env"])
                    self.assertIn("--upgrade-github-runner", shlex.join(stream.call_args.args[0]))
                    if outcome != "success":
                        self.assertIn("GitHub runner registration deferred:", output.getvalue())
                        self.assertFalse(configured.ci_registration_payload)
                    else:
                        self.assertTrue(configured.ci_registration_payload)
                self.assertFalse(build.exists())
                self.assertEqual(errors.getvalue(), "")
                self.assertNotIn("secret-", output.getvalue())
                self.assertNotIn("A" * 40, output.getvalue())


class InstallationTests(unittest.TestCase):
    """Exercise first publication in a private tree, mocking account/host commands."""

    def setUp(self) -> None:
        temporary_directory = tempfile.TemporaryDirectory
        self.root = Path(self.enterContext(temporary_directory()))
        self.opt = self.root / "opt"
        self.opt.mkdir()
        self.runtime = self.root / "run"
        self.runtime.mkdir()
        paths = {"APP": self.opt / "runner", "DATA": self.root / "data",
                 "HOME": self.root / "data/home", "HOOK_DIR": self.root / "etc/hook",
                 "HOOK": self.root / "etc/hook/job-started.sh", "POLICY": self.root / "etc/policy.json",
                 "TOKEN_FILE": self.root / "registration-token"}
        for name, path in paths.items():
            self.enterContext(patch.object(steps, name, str(path)))
        self.token = Path(steps.TOKEN_FILE)
        self.token.write_bytes(b"A" * 40)
        self.token.chmod(0o600)
        self.enterContext(patch.object(steps, "check_runner_platform"))
        self.latest = self.enterContext(patch.object(steps, "_latest_runner_release", return_value=RELEASE))
        self.enterContext(patch.object(steps, "configure_maintenance_timer", return_value=True))
        self.enterContext(patch("lib.builds.coordinator.ensure_coordinator"))
        self.enterContext(patch("lib.builds.coordinator.maintenance", side_effect=nullcontext))
        self.enterContext(patch.object(steps, "reject_active_legacy_runner"))
        self.enterContext(patch.object(steps, "runner_lock", side_effect=nullcontext))
        self.enterContext(patch.object(gate, "check_installation"))
        self.enterContext(patch.object(steps, "is_dry_run", return_value=False))
        account = SimpleNamespace(pw_uid=123, pw_gid=123)
        self.enterContext(patch.object(steps, "_account", return_value=account))
        self.enterContext(patch.object(steps.pwd, "getpwnam", return_value=account))
        chown = self.enterContext(patch.object(steps.os, "chown"))
        self.enterContext(patch.object(steps, "_prepare_queue"))
        self.missing_packages = self.enterContext(
            patch.object(steps, "missing_packages", return_value=list(steps._RUNNER_APT_PACKAGES))
        )

        def directory(path, **kwargs):
            Path(path).mkdir(parents=True, exist_ok=True)
            Path(path).chmod(kwargs.get("mode", 0o755))

        def staging(**kwargs):
            if kwargs["dir"] == "/opt":
                kwargs = kwargs | {"dir": str(self.opt)}
            elif kwargs["dir"] == "/run":
                kwargs = kwargs | {"dir": str(self.runtime)}
            else:
                self.assertTrue(Path(kwargs["dir"]).is_relative_to(Path(steps.APP)))
            return temporary_directory(**kwargs)

        def download(destination, url, digest):
            self.assertEqual((url, digest), self.latest.return_value[1:])
            with tarfile.open(destination, "w:gz") as archive:
                for name in ("bin/Runner.Listener", "bin/Runner.Worker", "config.sh"):
                    member = tarfile.TarInfo(name)
                    member.mode, member.size = 0o755, 4
                    archive.addfile(member, io.BytesIO(b"code"))

        def register(application, _policy, token, _account):
            self.assertEqual(token, b"A" * 40)
            for name in (".runner", ".credentials", ".credentials_rsaparams"):
                (application / name).write_text("generated configuration")

        self.probe = unittest.mock.Mock(return_value=VERSION + "\n")

        def run(command, **kwargs):
            if command[0] != "/usr/sbin/runuser":
                return subprocess.CompletedProcess(command, 0)
            application = Path(kwargs["cwd"])
            diagnostics = application / "_diag"
            self.assertEqual(command, ["/usr/sbin/runuser", "-u", ACCOUNT, "--",
                                       str(application / "bin/Runner.Listener"), "--version"])
            self.assertEqual(application.stat().st_mode & 0o777, 0o755)
            self.assertTrue(diagnostics.is_symlink())
            self.assertEqual(diagnostics.resolve().parent, self.runtime)
            self.assertEqual(diagnostics.stat().st_mode & 0o777, 0o700)
            chown.assert_called_with(str(diagnostics.resolve()), account.pw_uid, account.pw_gid)
            (diagnostics / "Listener.log").write_text("version probe")
            return subprocess.CompletedProcess(command, 0, self.probe())

        self.enterContext(patch.object(steps, "_directory", side_effect=directory))
        self.enterContext(patch.object(steps.tempfile, "TemporaryDirectory", side_effect=staging))
        self.enterContext(patch.object(steps, "_download_release", side_effect=download))
        self.register = self.enterContext(patch.object(steps, "_register", side_effect=register))
        self.run = self.enterContext(patch.object(steps, "run", side_effect=run))

        def activate(_units, **_kwargs):
            current = json.loads(Path(steps.POLICY).read_text())
            self.assertEqual(Path(steps.HOOK).read_text(), steps.render_hook())
            for name in (".env", ".path", "bin/Runner.Worker"):
                self.assertTrue(Path(steps.APP, name).is_file())
            self.assertEqual(bool(_kwargs["activate"]), current["registration"] == "registered")

        self.units = self.enterContext(patch.object(steps, "replace_units", side_effect=activate))

    def test_first_install_publishes_complete_durable_tree_before_activation(self) -> None:
        with (patch.object(steps, "fsync_tree", wraps=steps.fsync_tree) as sync,
              patch.object(steps, "rename_path_durable", wraps=steps.rename_path_durable) as rename):
            steps.setup_github_runner(config(ci_registration_payload=True))
        self.assertEqual(sync.call_args.args[0], rename.call_args.args[0])
        self.assertEqual(rename.call_args.args[1], steps.APP)
        self.assertTrue(Path(steps.APP, "bin/Runner.Worker").is_file())
        self.assertEqual(Path(steps.APP, "_diag").readlink(), Path(steps.DATA, "diag"))
        self.assertEqual(Path(steps.APP, ".env").read_text(), "")
        self.assertEqual(Path(steps.HOOK).read_text(), steps.render_hook())
        self.assertEqual(json.loads(Path(steps.POLICY).read_text()), policy())
        self.assertFalse(self.token.exists())
        self.assertEqual(list(self.opt.iterdir()), [Path(steps.APP)])
        self.assertEqual(list(self.runtime.iterdir()), [])
        self.assertEqual(self.units.call_args_list, [unittest.mock.call({SERVICE: steps.render_unit()}, activate=()),
                                                   unittest.mock.call({SERVICE: steps.render_unit()}, activate=(SERVICE,))])
        self.assertTrue(all("docker" not in shlex.join(call.args[0]) for call in self.run.call_args_list))

    def test_registration_failure_consumes_token_and_leaves_disabled_pending_installation_retryable(self) -> None:
        self.register.side_effect = steps.RunnerRegistrationError("start")
        with patch("sys.stdout", new_callable=io.StringIO) as output:
            steps.setup_github_runner(config(ci_registration_payload=True))
        self.assertIn("could not start", output.getvalue())
        self.assertIn("Setup will continue", output.getvalue())
        self.assertFalse(self.token.exists())
        self.assertEqual(json.loads(Path(steps.POLICY).read_text())["registration"], "pending")
        self.assertTrue(Path(steps.APP, "bin/Runner.Worker").is_file())
        self.units.assert_called_once_with({SERVICE: steps.render_unit()}, activate=())
        self.assertIn(unittest.mock.call(["systemctl", "disable", "--now", SERVICE], timeout=120), self.run.call_args_list)
        self.register.side_effect = lambda application, *_: [(application / name).write_text("generated")
                                                           for name in (".runner", ".credentials", ".credentials_rsaparams")]
        self.token.write_bytes(b"A" * 40)
        self.token.chmod(0o600)
        steps.setup_github_runner(config(ci_registration_payload=True))
        self.assertEqual(json.loads(Path(steps.POLICY).read_text())["registration"], "registered")

    def test_tokenless_install_and_update_stay_pending_until_later_registration(self) -> None:
        steps.setup_github_runner(config())
        self.register.assert_not_called()
        self.assertEqual(json.loads(Path(steps.POLICY).read_text())["registration"], "pending")
        steps.setup_github_runner(config())
        self.assertTrue(all(call.kwargs["activate"] == () for call in self.units.call_args_list))
        steps.setup_github_runner(config(ci_registration_payload=True))
        self.register.assert_called_once()
        steps.setup_github_runner(config())
        self.register.assert_called_once()
        self.assertEqual(self.units.call_args.kwargs["activate"], (SERVICE,))

    def test_panel_operation_registers_existing_pending_files_without_persisting_token(self) -> None:
        steps.setup_github_runner(config())
        self.token.unlink()
        pending = json.loads(Path(steps.POLICY).read_text())
        with patch.object(gate, "check_installation", return_value=pending):
            steps.register_pending_runner(b"A" * 40)
        self.assertEqual(json.loads(Path(steps.POLICY).read_text()), policy())
        self.assertEqual(self.units.call_args.kwargs["activate"], (SERVICE,))
        self.register.assert_called_once()
        for path in self.root.rglob("*"):
            if path.is_file() and not path.is_symlink():
                self.assertNotIn(b"A" * 40, path.read_bytes(), str(path))

    def test_partial_credentials_are_retired_and_registration_can_retry(self) -> None:
        steps.setup_github_runner(config())
        Path(steps.APP, ".credentials").write_text("incomplete")
        steps.setup_github_runner(config(ci_registration_payload=True))
        self.register.assert_called_once()
        retired = list(Path(steps.DATA).glob("retired-registration-*/.credentials"))
        self.assertEqual(len(retired), 1)
        self.assertEqual(retired[0].read_text(), "incomplete")

    def test_pending_organization_can_change_to_repository_without_credentials(self) -> None:
        steps.setup_github_runner(config(ci_repository="", ci_organization="owner", ci_runner_group="CI"))
        steps.setup_github_runner(config(ci_labels=["new-label"], ci_registration_payload=True))
        self.assertEqual(self.register.call_args.args[1]["repository"], "owner/repo")
        self.assertEqual(json.loads(Path(steps.POLICY).read_text())["registration"], "registered")

    def test_registered_scope_and_labels_can_be_replaced_or_left_pending(self) -> None:
        steps.setup_github_runner(config(ci_registration_payload=True))
        steps.setup_github_runner(config(ci_repository="owner/second", ci_labels=["second"]))
        self.assertEqual(json.loads(Path(steps.POLICY).read_text())["registration"], "pending")
        self.assertFalse(Path(steps.APP, ".credentials").exists())
        self.assertEqual(len(list(Path(steps.DATA).glob("retired-registration-*/.credentials"))), 1)
        self.token.write_bytes(b"A" * 40)
        self.token.chmod(0o600)
        steps.setup_github_runner(config(ci_repository="owner/second", ci_labels=["second"], ci_registration_payload=True))
        self.assertEqual(json.loads(Path(steps.POLICY).read_text())["registration"], "registered")

    def test_activation_failure_preserves_registration_for_tokenless_service_repair(self) -> None:
        self.units.side_effect = [None, RuntimeError("activation failed")]
        steps.setup_github_runner(config(ci_registration_payload=True))
        self.assertEqual(json.loads(Path(steps.POLICY).read_text())["registration"], "registered")
        self.assertTrue(Path(steps.APP, ".credentials").exists())
        self.units.side_effect = None
        steps.setup_github_runner(config())
        self.register.assert_called_once()
        self.assertEqual(self.units.call_args.kwargs["activate"], (SERVICE,))

    def test_unusable_token_is_removed_and_setup_continues_pending(self) -> None:
        self.token.chmod(0o644)
        steps.setup_github_runner(config(ci_registration_payload=True))
        self.assertFalse(self.token.exists())
        self.assertEqual(json.loads(Path(steps.POLICY).read_text())["registration"], "pending")
        self.register.assert_not_called()

    def test_failed_policy_publication_leaves_stopped_runner_for_repair(self) -> None:
        steps.setup_github_runner(config(ci_registration_payload=True))
        self.units.reset_mock()
        with patch.object(steps, "write_json_atomic", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                steps.setup_github_runner(config(ci_allowed_users=["bob"]))
        self.assertEqual(self.run.call_args.args[0], ["systemctl", "stop", SERVICE])
        self.assertEqual(json.loads(Path(steps.POLICY).read_text()), policy())
        self.units.assert_not_called()

    def make_outdated(self, paths: steps.RunnerPaths | None = None, *, version: str = "2.338.0") -> dict:
        paths = paths or steps._paths()
        saved = json.loads(Path(paths.policy).read_text()) | {"runner_version": version}
        Path(paths.policy).write_text(json.dumps(saved))
        Path(paths.app, "bin/Runner.Listener").write_bytes(b"old listener")
        return saved

    def test_release_upgrade_preserves_registration_state_and_workspaces_without_a_token(self) -> None:
        for registered in (False, True):
            with self.subTest(registered=registered):
                steps.setup_github_runner(config(ci_registration_payload=registered))
                self.make_outdated()
                credentials = {name: (Path(steps.APP, name).read_bytes(), Path(steps.APP, name).stat().st_ino)
                               for name in steps.CREDENTIAL_FILES if Path(steps.APP, name).exists()}
                workspace = Path(steps.DATA, "work/project")
                workspace.write_text("keep workspace")
                # Nested application state belongs to other repository
                # listeners and must never move with the primary release.
                nested = Path(steps.APP, "instances/fixture/keep")
                nested.parent.mkdir(parents=True, exist_ok=True)
                nested.write_text("keep other runner")
                registrations = self.register.call_count
                with patch.object(steps, "_download_release", wraps=steps._download_release) as download:
                    steps.setup_github_runner(config())
                download.assert_called_once()
                self.assertEqual(Path(steps.APP, "bin/Runner.Listener").read_bytes(), b"code")
                self.assertEqual(json.loads(Path(steps.POLICY).read_text())["runner_version"], VERSION)
                self.assertEqual(self.register.call_count, registrations)
                self.assertEqual({name: (Path(steps.APP, name).read_bytes(), Path(steps.APP, name).stat().st_ino)
                                  for name in credentials}, credentials)
                self.assertEqual(workspace.read_text(), "keep workspace")
                self.assertEqual(nested.read_text(), "keep other runner")
                self.assertEqual(self.units.call_args.kwargs["activate"], (SERVICE,) if registered else ())
                self.assertFalse(Path(steps.HOOK_DIR, "release-recovery.json").exists())
                self.assertEqual(list(Path(steps.APP).glob(".basaltwater-release-recovery-*")), [])

    def test_release_failure_and_cancellation_restore_files_and_allow_retry(self) -> None:
        steps.setup_github_runner(config(ci_registration_payload=True))
        previous = self.make_outdated()
        rename, write = steps.rename_path_durable, steps.write_json_atomic
        for failure in ("before-rename", "after-rename", "policy", "cancel"):
            failed = False

            def move(source, destination):
                nonlocal failed
                if destination == str(Path(steps.APP, "bin")) and not failed and failure != "policy":
                    failed = True
                    if failure == "after-rename":
                        rename(source, destination)
                    if failure == "cancel":
                        raise KeyboardInterrupt()
                    raise OSError("publication failed")
                rename(source, destination)

            def publish(path, value, **kwargs):
                nonlocal failed
                if path == steps.POLICY and value["runner_version"] == VERSION and failure == "policy" and not failed:
                    failed = True
                    raise OSError("policy publication failed")
                write(path, value, **kwargs)

            self.units.reset_mock()
            with self.subTest(failure=failure), patch.object(steps, "rename_path_durable", side_effect=move), \
                    patch.object(steps, "write_json_atomic", side_effect=publish):
                with self.assertRaises(KeyboardInterrupt if failure == "cancel" else OSError):
                    steps.setup_github_runner(config())
            self.assertEqual(json.loads(Path(steps.POLICY).read_text()), previous)
            self.assertEqual(Path(steps.APP, "bin/Runner.Listener").read_bytes(), b"old listener")
            self.assertEqual(Path(steps.APP, ".credentials").read_text(), "generated configuration")
            self.units.assert_not_called()
            self.assertFalse(Path(steps.HOOK_DIR, "release-recovery.json").exists())
        steps.setup_github_runner(config())
        self.assertEqual(json.loads(Path(steps.POLICY).read_text())["runner_version"], VERSION)
        self.register.assert_called_once()

    def test_candidate_version_failure_discards_diagnostics_and_preserves_live_runner(self) -> None:
        steps.setup_github_runner(config(ci_registration_payload=True))
        previous = self.make_outdated()
        diagnostic = Path(steps.DATA, "diag/Listener.log")
        diagnostic.write_text("live diagnostics")
        self.probe.return_value = previous["runner_version"]
        for failure, expected_error in ((None, ValueError),
                                        (subprocess.TimeoutExpired("Runner.Listener", 30), subprocess.TimeoutExpired)):
            with self.subTest(error=expected_error):
                self.probe.side_effect = failure
                self.run.reset_mock()
                with self.assertRaises(expected_error):
                    steps.setup_github_runner(config())
                self.assertFalse(any(call.args[0][0] == "systemctl" for call in self.run.call_args_list))
                self.assertEqual(json.loads(Path(steps.POLICY).read_text()), previous)
                self.assertEqual(Path(steps.APP, "bin/Runner.Listener").read_bytes(), b"old listener")
                self.assertEqual(diagnostic.read_text(), "live diagnostics")
                self.assertEqual(list(self.runtime.iterdir()), [])

    def test_scheduled_update_skips_busy_capacity_and_preserves_credentials_on_retry(self) -> None:
        from lib.builds.coordinator import CoordinatorBusy

        steps.setup_github_runner(config(ci_registration_payload=True))
        self.make_outdated()
        with patch("lib.builds.coordinator.host_slot", side_effect=CoordinatorBusy("busy")):
            steps.update_github_runners()
        self.assertEqual(Path(steps.APP, "bin/Runner.Listener").read_bytes(), b"old listener")
        with patch("lib.builds.coordinator.host_slot", return_value=nullcontext()), \
                patch.object(steps, "_legacy_runner_state",
                             return_value={"ActiveState": "active", "SubState": "running", "MainPID": "321"}), \
                patch.object(steps.time, "sleep"), \
                patch.object(steps, "_legacy_runner_idle", return_value=True):
            steps.update_github_runners()
        self.assertEqual(json.loads(Path(steps.POLICY).read_text())["runner_version"], VERSION)
        self.assertEqual(Path(steps.APP, ".credentials").read_text(), "generated configuration")
        self.assertEqual(self.run.call_args.args[0], ["systemctl", "start", SERVICE])
        self.assertEqual(list(self.runtime.iterdir()), [])

    def test_scheduled_update_restores_the_running_release_after_candidate_start_fails(self) -> None:
        steps.setup_github_runner(config(ci_registration_payload=True))
        previous = self.make_outdated(version=steps.MINIMUM_RUNNER_VERSION)
        listener = Path(steps.APP, "bin/Runner.Listener")
        marker = Path(steps.HOOK_DIR, gate.RELEASE_ACTIVATION)
        run = self.run.side_effect

        for failure in ("start", "listener exits"):
            running = {"ActiveState": "active", "SubState": "running", "MainPID": "321"}
            stopped = {"ActiveState": "inactive", "SubState": "dead", "MainPID": "0"}
            statuses = [running] + ([running, stopped] if failure == "listener exits" else []) + [stopped, running, running]
            starts = []

            def systemctl(command, **options):
                if command == ["systemctl", "start", SERVICE]:
                    self.assertTrue(marker.exists())
                    starts.append(listener.read_bytes())
                    if starts[-1] == b"code" and failure == "start":
                        raise RuntimeError("systemctl start failed")
                return run(command, **options)

            with (self.subTest(failure=failure), self.assertRaisesRegex(RuntimeError, "start"),
                  patch("lib.builds.coordinator.host_slot", return_value=nullcontext()),
                  patch.object(steps, "_legacy_runner_state", side_effect=statuses),
                  patch.object(steps, "_legacy_runner_idle", return_value=True),
                  patch.object(steps.time, "sleep"), patch.object(steps, "run", side_effect=systemctl)):
                steps.update_github_runners()
            self.assertEqual(starts, [b"code", b"old listener"])
            self.assertEqual(json.loads(Path(steps.POLICY).read_text()), previous)
            self.assertEqual(listener.read_bytes(), b"old listener")
            self.assertFalse(marker.exists())
            self.assertFalse(marker.with_name(gate.RELEASE_RECOVERY).exists())
            self.assertEqual(list(Path(steps.APP).glob(".basaltwater-release-recovery-*")), [])

    def test_scheduled_update_continues_to_other_instances_after_rollback(self) -> None:
        steps.setup_github_runner(config(ci_registration_payload=True))
        with patch.object(self.units, "side_effect", None):
            steps.setup_github_runner(config(ci_repository="", ci_repositories=["owner/repo", "owner/second"]))
        other = steps._paths(steps.repository_instance("owner/second"))
        previous = self.make_outdated(version=steps.MINIMUM_RUNNER_VERSION)
        other_previous = self.make_outdated(other, version=steps.MINIMUM_RUNNER_VERSION)
        self.assertEqual(other_previous["registration"], "pending")
        listener = Path(steps.APP, "bin/Runner.Listener")
        running = {"ActiveState": "active", "SubState": "running", "MainPID": "321"}
        stopped = {"ActiveState": "inactive", "SubState": "dead", "MainPID": "0"}
        statuses = iter([running, stopped, running, running])
        run = self.run.side_effect

        def systemctl(command, **options):
            if command == ["systemctl", "start", SERVICE] and listener.read_bytes() == b"code":
                raise RuntimeError("fixture start failed")
            return run(command, **options)

        with (self.assertRaisesRegex(RuntimeError, "fixture start failed"),
              patch("lib.builds.coordinator.host_slot", return_value=nullcontext()),
              patch.object(steps, "_legacy_runner_state", side_effect=lambda service: next(statuses) if service == SERVICE else stopped),
              patch.object(steps, "_legacy_runner_idle", return_value=True),
              patch.object(steps.time, "sleep"), patch.object(steps, "run", side_effect=systemctl) as commands):
            steps.update_github_runners()
        self.assertEqual(json.loads(Path(steps.POLICY).read_text()), previous)
        self.assertEqual(listener.read_bytes(), b"old listener")
        self.assertEqual(json.loads(Path(other.policy).read_text()), other_previous | {"runner_version": VERSION})
        self.assertEqual(Path(other.app, "bin/Runner.Listener").read_bytes(), b"code")
        self.assertNotIn(["systemctl", "start", other.service], [call.args[0] for call in commands.call_args_list])

    def test_download_failure_and_unsafe_old_install_do_not_change_the_runner(self) -> None:
        steps.setup_github_runner(config(ci_registration_payload=True))
        previous = self.make_outdated()
        with patch.object(steps, "_download_release", side_effect=ValueError("checksum mismatch")), self.assertRaises(ValueError):
            steps.setup_github_runner(config())
        self.assertEqual(json.loads(Path(steps.POLICY).read_text()), previous)
        self.assertEqual(Path(steps.APP, "bin/Runner.Listener").read_bytes(), b"old listener")
        with patch.object(gate, "check_installation", side_effect=ValueError("writable")), self.assertRaises(ValueError):
            steps.setup_github_runner(config())
        self.assertEqual(json.loads(Path(steps.POLICY).read_text()), previous)
        self.assertEqual(Path(steps.APP, "bin/Runner.Listener").read_bytes(), b"old listener")

    def test_failed_release_restoration_retains_journal_and_blocks_a_blind_retry(self) -> None:
        steps.setup_github_runner(config())
        self.make_outdated()
        rename = steps.rename_path_durable

        def fail(source, destination):
            if destination == str(Path(steps.APP, "bin")):
                raise OSError("cannot publish or restore bin")
            rename(source, destination)

        with patch.object(steps, "rename_path_durable", side_effect=fail), self.assertRaisesRegex(RuntimeError, "recovery required"):
            steps.setup_github_runner(config())
        marker = Path(steps.HOOK_DIR, "release-recovery.json")
        backup = Path(json.loads(marker.read_text())["backup_dir"])
        self.assertEqual(backup.stat().st_mode & 0o777, 0o700)
        self.assertEqual((backup / "application/bin/Runner.Listener").read_bytes(), b"old listener")
        with self.assertRaisesRegex(RuntimeError, "recovery required"):
            steps.setup_github_runner(config())

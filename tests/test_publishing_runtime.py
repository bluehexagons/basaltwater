"""Bounded native processes, credential redaction, and scheduler ownership."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from lib.agent_tasks import AgentTasks
from lib.publishing.auth import PublishingAuth, credential_paths, executable
from lib.publishing.itch import queue_check, work_check
from lib.publishing.store import PublishingBusy, file_lock
from lib.publishing.worker import execute, work
from tests import test_publishing as fixtures


class PublishingRuntimeTests(unittest.TestCase):
    complete = fixtures.PublishingTests.complete
    approve = fixtures.PublishingTests.approve

    def setUp(self):
        fixtures.PublishingTests.setUp(self)

    def test_steam_launcher_resolves_native_script_root_and_name(self):
        installation = self.home / ".local/share/basaltwater/steamcmd"
        installation.mkdir(parents=True)
        script = installation / "steamcmd.sh"
        script.write_text("#!/bin/sh\nexit 0\n")
        script.chmod(0o700)
        launchers = self.home / ".local/bin"
        launchers.mkdir(parents=True)
        (launchers / "steamcmd").symlink_to(script)
        self.assertEqual(executable("steamcmd", self.home), str(script))

    def test_steam_native_cache_status_and_logout_cover_new_and_legacy_locations(self):
        auth = PublishingAuth(self.publisher)
        caches = [self.home / root / "config/config.vdf" for root in
                  ("Steam", ".local/share/Steam", ".local/share/basaltwater/steamcmd")]
        for cache in caches:
            cache.parent.mkdir(parents=True)
            cache.write_text('"InstallConfigStore"\n{\n  "ConnectCache"\n  {\n  }\n}\n')
            cache.chmod(0o600)

        def state():
            return next(tool["local_session"] for tool in self.publisher.status()["tools"]
                        if tool["provider"] == "steamcmd")

        self.assertEqual(state(), "absent")
        for cache in caches:
            with self.subTest(location=cache.relative_to(self.home)):
                cache.write_text('"ConnectCache"\n{\n  "fixture"\t\t"secret-fixture"\n}\n')
                login_users = cache.with_name("loginusers.vdf")
                login_users.write_text("fixture account state")
                libraries = cache.with_name("libraryfolders.vdf")
                libraries.write_text("preserve this")
                cache.chmod(0o644)
                self.assertEqual(state(), "unsafe-permissions")
                credential_paths("steamcmd", self.home)
                self.assertEqual(cache.stat().st_mode & 0o777, 0o600)
                self.assertEqual(state(), "present-unverified")
                self.assertNotIn("secret-fixture", str(self.publisher.status()))
                auth.logout("steamcmd")
                self.assertFalse(cache.exists())
                self.assertFalse(login_users.exists())
                self.assertEqual(libraries.read_text(), "preserve this")
                self.assertEqual(state(), "absent")

        outside = self.home / "unrelated-file"
        outside.write_text("preserve this")
        caches[0].symlink_to(outside)
        self.assertEqual(state(), "unsafe-permissions")
        with self.assertRaises(ValueError):
            auth.logout("steamcmd")
        self.assertEqual(outside.read_text(), "preserve this")

    def test_native_worker_discards_secrets_and_inherits_provider_lease(self):
        artifact = self.publisher.prepare("game")
        run = self.publisher.upload(artifact["id"])
        process = MagicMock()
        process.poll.side_effect = [None, 0]
        process.wait.return_value = 0
        process.pid = 12345
        selector = MagicMock()
        selector.get_map.return_value = {}
        selector.select.return_value = [(SimpleNamespace(fd=42, fileobj=process.stdout), 1)]
        with patch("lib.publishing.worker.subprocess.Popen") as popen, patch("lib.publishing.worker.selectors.DefaultSelector") as select, \
                patch("lib.publishing.worker.os.read", return_value=b'SECRET\n{"type":"result","value":{"buildId":42}}\n'), \
                patch("lib.publishing.worker.os.killpg"), patch.dict(os.environ, {"BUTLER_API_KEY": "SECRET", "LD_PRELOAD": "SECRET"}):
            popen.return_value.__enter__.return_value = process
            select.return_value.__enter__.return_value = selector
            result = execute(self.publisher, run, ["/fake/butler"], lease_fd=99)
        self.assertEqual(result["state"], "uploaded")
        self.assertEqual(result["receipt"], "42")
        self.assertNotIn("SECRET", str(result))
        self.assertEqual(popen.call_args.kwargs["pass_fds"], (99,))
        self.assertNotIn("LD_PRELOAD", popen.call_args.kwargs["env"])
        self.assertNotIn("BUTLER_API_KEY", popen.call_args.kwargs["env"])

    def test_cancelled_process_never_claims_safe_rollback(self):
        artifact = self.publisher.prepare("game")
        run = self.publisher.upload(artifact["id"])
        with self.publisher.store.transaction() as db:
            run["cancel_requested"] = True
            self.publisher.store.put(db, "runs", run)
        process = MagicMock()
        process.poll.return_value = None
        process.wait.return_value = 0
        with patch("lib.publishing.worker.subprocess.Popen") as popen, patch("lib.publishing.worker.os.killpg") as kill, \
                patch("lib.publishing.worker.selectors.DefaultSelector"):
            popen.return_value.__enter__.return_value = process
            result = execute(self.publisher, run, ["/fake/butler"])
        self.assertEqual(result["state"], "unknown")
        self.assertEqual(result["receipt"], "")
        self.assertTrue(kill.called)

    def test_recovery_waits_for_native_exit_and_holds_the_next_upload(self):
        first = self.publisher.upload(self.publisher.prepare("game")["id"])
        (self.output / "game.bin").write_text("Next version")
        self.complete()
        second = self.publisher.upload(self.publisher.prepare("game")["id"])
        root = self.publisher.store.root
        staging = root / "archive-work/butler"
        staging.mkdir(parents=True, mode=0o700)
        (staging / "in-use").touch()
        with self.publisher.store.transaction() as db:
            self.publisher.store.put(db, "runs", {**first, "state": "running"})

        with patch("lib.publishing.worker.os.geteuid", return_value=1000), patch("lib.publishing.worker.execute") as native:
            with file_lock(root / "butler.lock"):
                work(self.publisher, queue="dispatch")
                records = {run["id"]: run for run in self.publisher.status()["runs"]}
                self.assertEqual(records[first["id"]]["state"], "running")
                self.assertEqual(records[second["id"]]["state"], "queued")
                self.assertTrue((staging / "in-use").exists())
            work(self.publisher, queue="dispatch")
            native.assert_not_called()
        records = {run["id"]: run for run in self.publisher.status()["runs"]}
        self.assertEqual(records[first["id"]]["state"], "unknown")
        self.assertEqual(records[second["id"]]["state"], "preflight-failed")
        self.assertFalse(staging.exists())

    def test_interrupted_butler_upload_keeps_assignment_before_output_tail_rotates(self):
        artifact = self.publisher.prepare("game")
        run = self.publisher.upload(artifact["id"], principal="operator")
        process = MagicMock()
        process.poll.side_effect = [None] * 20 + [1]
        process.wait.return_value = 1
        selector = MagicMock()
        selector.get_map.return_value = {}
        selector.select.return_value = [(SimpleNamespace(fd=42, fileobj=process.stdout), 1)]

        def chunks():
            yield b'{"type":"buildCreated","buildId":99,"channel":"other"}\n{"type":"buildCreated",'
            yield b'"buildId":42,"channel":"linux","extra":"FIXTURE_RAW_OUTPUT"}\n'
            with self.publisher.store.transaction() as db:
                saved = self.publisher.store.get(db, "runs", run["id"])
            self.assertEqual(saved["state"], "running")
            self.assertEqual(saved["itch_assigned_build_id"], "42")
            self.assertNotIn("FIXTURE_RAW_OUTPUT", str(saved))
            yield from [b"x" * 4095 + b"\n"] * 17
            yield b""

        with patch("lib.publishing.worker.os.geteuid", return_value=1000), \
                patch("lib.publishing.worker.upload_command", return_value=["/fake/butler"]), \
                patch("lib.publishing.worker.subprocess.Popen") as popen, \
                patch("lib.publishing.worker.selectors.DefaultSelector") as select, \
                patch("lib.publishing.worker.os.read", side_effect=chunks()), patch("lib.publishing.worker.os.killpg"):
            popen.return_value.__enter__.return_value = process
            select.return_value.__enter__.return_value = selector
            work(self.publisher, queue="dispatch")
        failed = self.publisher.status()["runs"][0]
        self.assertEqual((failed["state"], failed["receipt"], failed["itch_assigned_build_id"]), ("unknown", "", "42"))
        self.assertEqual(failed["exit_code"], 1)
        self.assertEqual(self.publisher.upload(artifact["id"])["id"], run["id"])

    def test_butler_final_receipt_must_agree_with_saved_assignment(self):
        run = self.publisher.upload(self.publisher.prepare("game")["id"])
        for assigned in ((42,), (42, 43)):
            process = MagicMock()
            process.poll.side_effect = [None, 0]
            process.wait.return_value = 0
            selector = MagicMock()
            selector.get_map.return_value = {}
            selector.select.return_value = [(SimpleNamespace(fd=42, fileobj=process.stdout), 1)]
            lines = [b'{"type":"buildCreated","buildId":%d,"channel":"linux"}\n' % build_id for build_id in assigned]
            lines.append(b'{"type":"result","value":{"buildId":43,"channel":"linux"}}\n')
            with self.subTest(assigned=assigned), patch("lib.publishing.worker.subprocess.Popen") as popen, \
                    patch("lib.publishing.worker.selectors.DefaultSelector") as select, \
                    patch("lib.publishing.worker.os.read", return_value=b"".join(lines)), patch("lib.publishing.worker.os.killpg"):
                popen.return_value.__enter__.return_value = process
                select.return_value.__enter__.return_value = selector
                result = execute(self.publisher, run, ["/fake/butler"])
            self.assertEqual((result["state"], result["receipt"]), ("uploaded-unverified", ""))
            self.assertEqual(self.publisher.status()["runs"][0]["itch_assigned_build_id"], "")

    def test_in_flight_check_cannot_replace_a_different_reconciled_build(self):
        run = self.publisher.upload(self.publisher.prepare("game")["id"])
        run.update(state="unknown", receipt="", itch_assigned_build_id="42")
        with self.publisher.store.transaction() as db:
            self.publisher.store.put(db, "runs", run)
        queue_check(self.publisher, run["id"])

        def reconcile_during_check(publishing, original, build_id):
            self.assertEqual(build_id, "42")
            publishing.reconcile_from_panel(original["id"], "uploaded", "99", "operator")
            queue_check(publishing, original["id"])
            return {"state": "observed", "result": "current", "head_build_id": "42"}

        with patch("lib.publishing.itch._observe", side_effect=reconcile_during_check):
            self.assertTrue(work_check(self.publisher))
        reconciled = self.publisher.status()["runs"][0]
        self.assertEqual((reconciled["state"], reconciled["receipt"]), ("operator-confirmed", "99"))
        self.assertEqual(reconciled["itch_check"]["state"], "queued")
        self.assertNotIn("itch_observation", reconciled)

    def test_uploaded_itch_build_is_followed_until_processing_finishes(self):
        run = self.publisher.upload(self.publisher.prepare("game")["id"])
        with patch("lib.publishing.worker.os.geteuid", return_value=1000), \
                patch("lib.publishing.worker.upload_command", return_value=["/fake/butler"]), \
                patch("lib.publishing.worker.execute", return_value={"state": "uploaded", "receipt": "42"}):
            work(self.publisher, queue="dispatch")
        self.assertTrue(self.publisher.status()["runs"][0]["itch_check"]["automatic"])
        answers = [{"state": "observed", "result": "processing"}, {"state": "observed", "result": "current", "head_build_id": "42"}]
        with patch("lib.publishing.itch._observe", side_effect=answers) as observe:
            self.assertTrue(work_check(self.publisher))
            waiting = self.publisher.status()["runs"][0]
            self.assertEqual((waiting["state"], waiting["itch_check"]["state"], waiting["itch_observation"]["result"]),
                             ("uploaded", "queued", "processing"))
            self.assertFalse(work_check(self.publisher))
            due = waiting["itch_check"]["next_at"]
            with patch.object(self.publisher, "start_worker") as start, patch("lib.publishing.workflow.now", return_value=due - 1):
                self.publisher.tick()
                start.assert_not_called()
            with patch.object(self.publisher, "start_worker") as start, patch("lib.publishing.workflow.now", return_value=due):
                self.publisher.tick()
                start.assert_called_once_with(queue="preparation")
            with patch("lib.publishing.itch.now", return_value=due):
                self.assertTrue(work_check(self.publisher))
                self.assertFalse(work_check(self.publisher))
        self.assertEqual([call.args[2] for call in observe.call_args_list], ["42", "42"])
        current = self.publisher.status()["runs"][0]
        self.assertEqual((current["id"], current["receipt"], current["itch_observation"]["result"]), (run["id"], "42", "current"))
        self.assertNotIn("next_at", current["itch_check"])

    def test_automatic_itch_checks_stop_and_allow_a_manual_check(self):
        run = self.publisher.upload(self.publisher.prepare("game")["id"])
        run.update(state="uploaded", receipt="42", itch_check={"state": "queued", "requested": 500, "automatic": True})
        with self.publisher.store.transaction() as db:
            self.publisher.store.put(db, "runs", run)
        with patch("lib.publishing.itch.now", return_value=1400), \
                patch("lib.publishing.itch._observe", return_value={"state": "observed", "result": "processing"}) as observe:
            self.assertTrue(work_check(self.publisher))
            self.assertFalse(work_check(self.publisher))
            observe.assert_called_once()
            final = self.publisher.status()["runs"][0]
            self.assertTrue(final["itch_check"]["automatic_ended"])
            self.assertNotIn("next_at", final["itch_check"])
            queue_check(self.publisher, run["id"])
            self.assertEqual(self.publisher.status()["runs"][0]["itch_check"], {"state": "queued", "requested": 1400})

    def test_butler_contention_does_not_spend_the_processing_check_window(self):
        run = self.publisher.upload(self.publisher.prepare("game")["id"])
        run.update(state="uploaded", receipt="42", itch_check={"state": "queued", "requested": 500, "automatic": True})
        with self.publisher.store.transaction() as db:
            self.publisher.store.put(db, "runs", run)
        with patch("lib.publishing.itch.now", return_value=1400), \
                patch("lib.publishing.itch._observe", side_effect=PublishingBusy("Fixture uploader still running")):
            self.assertTrue(work_check(self.publisher))
            self.assertFalse(work_check(self.publisher))
        self.assertNotIn("attempt", self.publisher.status()["runs"][0]["itch_check"])
        with patch("lib.publishing.itch.now", return_value=1415), \
                patch("lib.publishing.itch._observe", return_value={"state": "observed", "result": "processing"}):
            self.assertTrue(work_check(self.publisher))
        checked = self.publisher.status()["runs"][0]["itch_check"]
        self.assertEqual((checked["state"], checked["attempt"], checked["window_started"]), ("queued", 1, 1415))

    def test_unstartable_upload_can_be_explicitly_approved_again(self):
        artifact = self.publisher.prepare("game")
        run = self.publisher.upload(artifact["id"])
        with patch("lib.publishing.worker.os.geteuid", return_value=1000), \
                patch("lib.publishing.worker.upload_command", return_value=["/fake/butler"]), \
                patch("lib.publishing.worker.subprocess.Popen", side_effect=FileNotFoundError("PRIVATE PATH")):
            work(self.publisher, queue="dispatch")
        failed, = self.publisher.status()["runs"]
        self.assertEqual(failed["state"], "preflight-failed")
        self.assertIn("upload tool could not start", failed["message"])
        self.assertNotIn("PRIVATE PATH", str(failed))
        self.assertNotEqual(self.publisher.upload(artifact["id"])["id"], run["id"])

    def test_missing_butler_session_leaves_the_exact_build_available_for_a_fresh_approval(self):
        artifact = self.publisher.prepare("game")
        run = self.publisher.upload(artifact["id"])
        with patch("lib.publishing.worker.os.geteuid", return_value=1000), \
                patch("lib.publishing.worker.executable", return_value="/fake/butler"), \
                patch("lib.publishing.worker.execute") as native:
            work(self.publisher, queue="dispatch")
        native.assert_not_called()
        failed, = self.publisher.status()["runs"]
        self.assertEqual(failed["id"], run["id"])
        self.assertEqual(failed["state"], "preflight-failed")
        self.assertTrue(failed["needs_login"])
        self.assertNotEqual(self.publisher.upload(artifact["id"])["id"], run["id"])

    def test_invalid_storefront_lock_fails_a_queued_upload_without_dispatch(self):
        artifact = self.publisher.prepare("game")
        run = self.publisher.upload(artifact["id"])
        lock = self.publisher.store.root / "butler.lock"
        lock.touch()
        lock.chmod(0o644)
        with patch("lib.publishing.worker.os.geteuid", return_value=1000), patch("lib.publishing.worker.execute") as native:
            work(self.publisher, queue="dispatch")
        native.assert_not_called()
        failed, = self.publisher.status()["runs"]
        self.assertEqual(failed["state"], "preflight-failed")
        self.assertIn("storefront lock", failed["message"])
        self.assertNotEqual(self.publisher.upload(artifact["id"])["id"], run["id"])

    def test_steam_success_receipt_must_match_requested_app(self):
        self.publisher.save_project("steam", str(self.repo), "steamcmd", "123", depot="124", username="publisher")
        run = self.publisher.upload(self.publisher.prepare("steam")["id"])
        success = b"Successfully finished AppID 123 build (BuildID 456)"
        timestamped = b"[2026-01-02 03:04:05]: " + success + b".\r\n"
        script = self.home / "app_build_123.vdf"
        log = self.home / "output/app_build_123.log"
        log.parent.mkdir()
        command = ["/fake/steamcmd", "+run_app_build", str(script), "+quit"]
        cases = ((success.replace(b"123", b"999"), b"", "uploaded-unverified"),
                 (success.replace(b"456", b"0"), b"", "uploaded-unverified"),
                 (b"Cannot read " + success + b".txt", b"", "uploaded-unverified"),
                 (success, success.replace(b"456", b"789"), "uploaded-unverified"),
                 (timestamped, timestamped, "uploaded"),
                 (b"Console omitted the completion line", timestamped, "uploaded"))
        for output, log_contents, expected in cases:
            log.write_bytes(log_contents)
            process = MagicMock()
            process.poll.side_effect = [None, 0]
            process.wait.return_value = 0
            selector = MagicMock()
            selector.get_map.return_value = {}
            selector.select.return_value = [(SimpleNamespace(fd=42, fileobj=process.stdout), 1)]
            with self.subTest(output=output), patch("lib.publishing.worker.subprocess.Popen") as popen, \
                    patch("lib.publishing.worker.selectors.DefaultSelector") as select, \
                    patch("lib.publishing.worker.os.read", return_value=output), patch("lib.publishing.worker.os.killpg"):
                popen.return_value.__enter__.return_value = process
                select.return_value.__enter__.return_value = selector
                outcome = execute(self.publisher, run, command)
            self.assertEqual(outcome["state"], expected)
            self.assertEqual(outcome["receipt"], "456" if expected == "uploaded" else "")

    def test_local_steam_upload_reclaims_work_files_under_the_provider_lease(self):
        self.publisher.save_project("steam", str(self.repo), "steamcmd", "123", depot="124", username="publisher")
        artifact = self.publisher.prepare("steam")
        run = self.publisher.upload(artifact["id"])
        workdir = self.publisher.store.root / "archive-work" / "steamcmd"
        workdir.mkdir(parents=True, mode=0o700)
        (workdir / "stale").write_text("Interrupted work")

        def finish(publishing, claimed, command, *, lease_fd):
            self.assertEqual(claimed["id"], run["id"])
            self.assertFalse((workdir / "stale").exists())
            script = Path(command[-2])
            self.assertTrue(script.is_relative_to(workdir))
            self.assertTrue(script.is_file())
            (script.parent / "output" / "cache").write_text("Native build cache")
            return {"state": "uploaded", "receipt": "456"}

        with patch("lib.publishing.worker.os.geteuid", return_value=1000), \
                patch("lib.publishing.worker.executable", return_value="/fake/steamcmd"), \
                patch("lib.publishing.worker.execute", side_effect=finish) as execute:
            work(self.publisher, queue="dispatch")
        execute.assert_called_once()
        self.assertFalse(workdir.exists())
        self.publisher.verify_snapshot(artifact)
        self.assertEqual(self.publisher.status()["runs"][0]["receipt"], "456")

    def test_auth_failure_pauses_all_provider_jobs(self):
        self.publisher.schedule("game", 60)
        artifact = self.publisher.prepare("game")
        self.publisher.upload(artifact["id"])
        with patch("lib.publishing.worker.os.geteuid", return_value=1000), patch("lib.publishing.worker.upload_command", return_value=["/fake/butler"]), \
                patch("lib.publishing.worker.execute", return_value={"state": "unknown", "needs_login": True}):
            work(self.publisher)
        self.assertEqual(self.publisher.status()["jobs"][0]["state"], "paused")

    def test_failed_login_spawn_closes_pty_and_provider_lock(self):
        master, slave = os.pipe()
        auth = PublishingAuth(self.publisher)
        with patch("lib.publishing.auth.os.geteuid", return_value=1000), patch("lib.publishing.auth.executable", return_value="/fake/butler"), \
                patch("lib.publishing.auth.pty.openpty", return_value=(master, slave)), \
                patch("lib.publishing.auth.termios.tcgetattr", return_value=[0, 0, 0, 0, 0, 0, []]), \
                patch("lib.publishing.auth.termios.tcsetattr"), patch("lib.publishing.auth.subprocess.Popen", side_effect=OSError("unavailable")):
            with self.assertRaises(OSError):
                auth.begin("butler")
        for fd in (master, slave):
            with self.assertRaises(OSError):
                os.fstat(fd)
        with file_lock(self.publisher.store.root / "butler.lock"):
            pass

    def test_zero_exit_login_requires_saved_files_and_stays_unverified(self):
        auth = PublishingAuth(self.publisher)
        for provider in ("steamcmd", "butler"):
            native = credential_paths(provider, self.home)
            saved = native / "config/config.vdf" if provider == "steamcmd" else native
            if provider == "steamcmd":
                saved.parent.mkdir(parents=True)
                saved.write_text('"InstallConfigStore"\n{\n  "AutoUpdateWindowEnabled" "0"\n}\n')
                saved.chmod(0o600)
            for present in (False, True):
                if present:
                    saved.write_text('"ConnectCache"\n{\n  "fixture" "cached"\n}\n' if provider == "steamcmd" else "fixture native state")
                    saved.chmod(0o600)
                master, slave = os.pipe()
                os.close(slave)
                process = MagicMock()
                process.poll.return_value = 0
                process.wait.return_value = 0
                session = {"id": provider, "provider": provider, "username": "publisher", "process": process,
                           "master": master, "state": "running"}
                lease = MagicMock()
                lease.__exit__.side_effect = lambda *_: self.assertEqual(session["state"], "running")
                with self.subTest(provider=provider, present=present), \
                        patch.object(auth, "_kill"), patch("lib.publishing.auth.selectors.DefaultSelector"):
                    auth._run(session, lease)
                with self.publisher.store.transaction() as db:
                    account = self.publisher.store.get(db, "accounts", provider)
                self.assertEqual(account["state"], "present-unverified" if present else "needs-login")
                self.assertEqual(session["state"], "complete" if present else "failed")
                self.assertNotIn("locally-authenticated", str(account))
                lease.__exit__.assert_called_once()
                with self.assertRaises(OSError):
                    os.fstat(master)

    def test_stale_page_cannot_send_a_password_to_the_next_steam_prompt(self):
        auth = PublishingAuth(self.publisher)
        auth._sessions = {"fixture": {"id": "fixture", "state": "running", "challenge": "guard", "master": 123}}
        with patch("lib.publishing.auth.os.write") as write:
            with self.assertRaisesRegex(ValueError, "not waiting for this input"):
                auth.respond("fixture", "password", "synthetic password")
            write.assert_not_called()
            auth.respond("fixture", "guard", "CODE")
            write.assert_called_once_with(123, b"CODE\n")
        self.assertEqual(auth.views()[0]["challenge"], "waiting")

    def test_background_polling_does_not_release_lease_while_exiting(self):
        tasks = AgentTasks(str(self.home))
        tasks._thread = MagicMock()
        tasks._thread.is_alive.return_value = True
        fd = os.open(self.home / "lease", os.O_CREAT | os.O_RDWR, 0o600)
        tasks._lease = fd
        tasks.close()
        self.assertEqual(tasks._lease, fd)
        tasks._thread.is_alive.return_value = False
        tasks.close()
        self.assertIsNone(tasks._lease)
        with self.assertRaises(OSError):
            os.fstat(fd)

    def test_background_errors_never_expose_callback_secrets(self):
        tasks = AgentTasks(str(self.home), background_tick=MagicMock(side_effect=ValueError("SECRET")))
        tasks._stop = MagicMock()
        tasks._stop.is_set.side_effect = [False, True]
        tasks._background_loop()
        self.assertNotIn("SECRET", tasks.background_error)
        tasks._stop.wait.assert_called_once_with(timeout=15)

"""Local-player transfer and interrupted-run recovery."""

from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import hashlib
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from desktop import run_checkpoint
from lib.atomic_io import write_json_atomic
from lib.desktop_cli import add_desktop_subparser, run_desktop_command


class SeatHandoffTest(unittest.TestCase):
    def run_cli(self, *args, expected_status=0, native=False):
        parser = argparse.ArgumentParser()
        add_desktop_subparser(parser.add_subparsers())
        backend = "desktop.native_session" if native else "desktop.client.runtime"
        with redirect_stdout(stdout := StringIO()), patch(f"{backend}.request") as request:
            prefix = ["desktop", "--native"] if native else ["desktop"]
            status = run_desktop_command(parser.parse_args([*prefix, "evidence", "run", *map(str, args)]))
        request.assert_not_called()
        self.assertEqual(status, expected_status, stdout.getvalue())
        return json.loads(stdout.getvalue())

    def test_routine_context_refusal_points_to_artifact_without_appending(self):
        with tempfile.TemporaryDirectory() as directory:
            started = run_checkpoint.start("run", "match", "play", output=str(Path(directory) / "run"))
            ledger = Path(started["artifact"])
            receipt = ledger.with_name("action.json")
            write_json_atomic(str(receipt), {"input_id": "earlier", "input_delivery": "completed"})
            before = ledger.read_bytes()
            command = ("context", str(ledger), "--context", "compacted", "--expect-events", "1")
            refused = self.run_cli(*command, "--last-action", str(receipt), expected_status=2)
            self.assertEqual((refused["issue"], refused["stage"], refused["effect"]),
                             ("invalid_input", "validation", "none"))
            self.assertIn("--artifact PATH", refused["error"])
            self.assertEqual(ledger.read_bytes(), before)
            result = self.run_cli(*command, "--artifact", str(receipt))
            self.assertEqual(result["events"], 2)
            self.assertEqual(result["started"], started["started"])
            self.assertEqual(result["last_context"]["artifacts"], [str(receipt)])
            self.assertIsNone(result["last_recovery"])

    def test_recovery_keeps_original_clocks_and_durable_result(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for phase, delivery in (("play", "completed"), ("play", "unknown"), ("settings-restoration", "unknown")):
                native = phase == "play"
                started = run_checkpoint.start("run", "match", phase, output=str(root / f"{phase}-{delivery}"),
                                               hard_seconds=300)
                ledger = started["artifact"]
                receipt = Path(ledger).with_name("action.json")
                checkpoint = Path(ledger).with_name("checkpoint.json")
                intent = Path(ledger).with_name("intent.json")
                write_json_atomic(str(receipt), {"input_id": "last-returned", "input_delivery": "completed"})
                write_json_atomic(str(checkpoint), {
                    "phase": phase, "turn": "shop-23" if phase == "play" else None, "next": "Inspect before any action"})
                write_json_atomic(str(intent), {"action": "apply", "input_id": "reply-missing"})
                run_checkpoint.update(ledger, "context", context="seat-one", expect_events=1)
                with self.assertRaisesRegex(ValueError, "changed before handoff"):
                    run_checkpoint.update(ledger, "context", context="seat-two", expect_events=1)
                recovery = self.run_cli("context", ledger, "--context", "recovery", "--expect-events", "2",
                    "--worker-failure", "opaque", "stopped" if delivery == "completed" else "unknown", delivery,
                    "--worker-checkpoint", str(checkpoint), "--last-action", str(receipt), "--artifact", str(intent),
                    native=native)
                frame = Path(ledger).with_name("fresh.json")
                observed = "shop-24" if phase == "play" else "settings"
                write_json_atomic(str(frame), {"observation_id": "a" * 32, "scene": observed})
                inspected = self.run_cli("checkpoint", ledger, "--artifact", str(frame), "--game-clock", observed,
                    "--note", "Discard prior shop anchor" if phase == "play" else "Inspect settings baseline",
                    native=native)
                self.assertEqual(inspected["latest"]["artifacts"], [str(frame)])
                self.assertEqual(inspected["latest"]["game_clock_observed"], observed)
                run_checkpoint.update(ledger, "context", context="coordinator", expect_events=4)
                shown = self.run_cli("show", ledger, native=native)
                self.assertEqual(shown["started"], started["started"])
                self.assertEqual((shown["run_id"], shown["match_id"]), ("run", "match"))
                self.assertEqual(shown["hard_limit_seconds"], 300)
                self.assertEqual(shown["last_context"]["context"], "coordinator")
                durable = shown["last_recovery"]
                self.assertEqual(durable, recovery["last_recovery"])
                self.assertEqual((durable["phase"], durable["event_index"]), (phase, 2))
                self.assertTrue(durable["fresh_observation_required"])
                self.assertFalse(durable["input_authority"])
                failure = durable["worker_failure"]
                self.assertEqual((failure["category"], failure["input_delivery"]), ("opaque", delivery))
                self.assertEqual(failure["worker_state"], "stopped" if delivery == "completed" else "unknown")
                self.assertEqual(failure["last_action"]["input_delivery"], "completed")
                for kind, path in (("checkpoint", checkpoint), ("last_action", receipt)):
                    self.assertEqual(failure[kind]["path"], str(path))
                    self.assertEqual(failure[kind]["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
                self.assertEqual(durable["artifacts"], [str(intent)])

    def test_known_delivery_cannot_disagree_with_pinned_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = run_checkpoint.start("run", "match", "play", output=str(Path(directory) / "run"))["artifact"]
            receipt = Path(ledger).with_name("action.json")
            write_json_atomic(str(receipt), {"input_delivery": "not-sent"})
            with self.assertRaisesRegex(ValueError, "disagrees with the reported delivery"):
                run_checkpoint.update(ledger, "context", context="recovery", last_action=str(receipt),
                                      worker_failure=["opaque", "stopped", "completed"])
            self.assertEqual(run_checkpoint.update(ledger)["events"], 1)

    def test_recheck_last_failure_preserves_unresolved_intent_and_clock(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ledger = Path(run_checkpoint.start("run-a", "attempt-a", "review", output=str(root / "run"),
                                               hard_seconds=300)["artifact"])
            no_pin = self.run_cli("show", ledger, "--check-recovery")["recovery_check"]
            self.assertFalse(no_pin["recorded"])
            self.assertEqual(no_pin["checkpoint"], "not_pinned")
            self.run_cli("show", ledger, "--pending-input-id", "later", expected_status=2)
            action, checkpoint = root / "action.json", root / "checkpoint.json"
            write_json_atomic(str(action), {"result": {"input_id": "earlier", "input_delivery": "completed"}})
            write_json_atomic(str(checkpoint), {"phase": "review", "next": "Inspect"})
            self.run_cli("context", ledger, "--context", "recovery", "--expect-events", "1",
                         "--worker-failure", "interrupted", "unknown", "unknown",
                         "--last-action", action, "--worker-checkpoint", checkpoint)
            self.run_cli("checkpoint", ledger, "--note", "Later checkpoint")
            before = ledger.read_bytes()
            self.assertNotIn("recovery_check", self.run_cli("show", ledger))
            for intended, match in (("earlier", "matched"), ("later", "different")):
                checked = self.run_cli("show", ledger, "--check-recovery", "--pending-input-id", intended,
                                       native=True)["recovery_check"]
                self.assertEqual(checked["checkpoint"], "verified")
                self.assertEqual(checked["last_action"], "verified")
                self.assertEqual(checked["pending_input_match"], match)
                self.assertEqual(checked["last_receipt_delivery"], "completed")
                self.assertEqual(checked["reported_delivery"], "unknown")
                self.assertEqual(checked["application_effect"], "unknown")
                self.assertFalse(checked["input_authority"])
            checkpoint.unlink()
            action.write_text('{"input_delivery":"completed","input_id":"later"}')
            changed = self.run_cli("show", ledger, "--check-recovery", "--pending-input-id", "later", expected_status=2)
            self.assertEqual(changed["events"], 3)
            self.assertEqual(changed["hard_limit_seconds"], 300)
            self.assertEqual(changed["recovery_check"]["checkpoint"], "unavailable")
            self.assertEqual(changed["recovery_check"]["last_action"], "mismatched")
            self.assertEqual(changed["recovery_check"]["pending_input_match"], "unverified")
            self.assertEqual(changed["recovery_check"]["last_receipt_delivery"], "unknown")
            self.assertEqual(ledger.read_bytes(), before)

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

from desktop import run_checkpoint
from lib.atomic_io import write_json_atomic
from lib.desktop_cli import add_desktop_subparser, run_desktop_command


class SeatHandoffTest(unittest.TestCase):
    def run_cli(self, *args, expected_status=0):
        parser = argparse.ArgumentParser()
        add_desktop_subparser(parser.add_subparsers())
        with redirect_stdout(stdout := StringIO()):
            status = run_desktop_command(parser.parse_args(["desktop", "evidence", "run", *args]))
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
            for delivery in ("completed", "unknown"):
                phase = "play" if delivery == "completed" else "settings-restoration"
                started = run_checkpoint.start("run", "match", phase, output=str(root / delivery), hard_seconds=300)
                ledger = started["artifact"]
                receipt = Path(ledger).with_name("action.json")
                checkpoint = Path(ledger).with_name("checkpoint.json")
                intent = Path(ledger).with_name("intent.json")
                write_json_atomic(str(receipt), {"input_id": "last-returned", "input_delivery": "completed"})
                write_json_atomic(str(checkpoint), {"phase": phase, "next": "Inspect before any action"})
                write_json_atomic(str(intent), {"action": "apply", "input_id": "reply-missing"})
                run_checkpoint.update(ledger, "context", context="seat-one", expect_events=1)
                with self.assertRaisesRegex(ValueError, "changed before handoff"):
                    run_checkpoint.update(ledger, "context", context="seat-two", expect_events=1)
                recovery = self.run_cli("context", ledger, "--context", "recovery", "--expect-events", "2",
                    "--worker-failure", "opaque", "stopped" if delivery == "completed" else "unknown", delivery,
                    "--worker-checkpoint", str(checkpoint), "--last-action", str(receipt), "--artifact", str(intent))
                run_checkpoint.update(ledger, "checkpoint", note="Coordinator inspected the saved settings baseline")
                run_checkpoint.update(ledger, "context", context="coordinator", expect_events=4)
                shown = self.run_cli("show", ledger)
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

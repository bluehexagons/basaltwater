from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from desktop import team_lease as lease, team_records as records
from lib.atomic_io import write_json_atomic
from lib.desktop_cli import add_desktop_subparser, run_desktop_command


class DesktopTeamTests(unittest.TestCase):
    def setUp(self):
        scratch = self.enterContext(tempfile.TemporaryDirectory())
        self.parent = Path(scratch)
        self.root = self.parent / "team"
        self.native = self.parent / "native"
        self.debian = self.parent / "debian"
        for folder in (self.native, self.debian):
            folder.mkdir(mode=0o700)
        instruction = self.parent / "instructions.md"
        instruction.write_text("Play one turn.", encoding="utf-8")
        worker = {"role": "player", "task": "Use the assigned board", "acceptance": "Ready is visible"}
        spec = self.parent / "spec.json"
        write_json_atomic(str(spec), {
            "assignment": "fixture", "objective": "Finish a turn",
            "resources": {"couch": "cachyos-native", "lab": "debian-desktop"}, "scopes": ["shared", "p1", "p2"],
            "workers": {
                "coordinator": {"role": "coordinator", "task": "Integrate results", "acceptance": "Reconcile closeout"},
                "p1": {**worker, "resource": "couch", "watches": ["shared", "p1"], "instructions": [str(instruction)]},
                "p2": {**worker, "resource": "couch", "watches": ["shared", "p2"]},
                "lab": {**worker, "resource": "lab"},
                "observer": {**worker, "role": "review", "watches": ["shared", "p2"]},
            },
        })
        self.briefs = records.prepare(spec, str(self.root))["briefs"]
        self.enterContext(patch.object(lease, "resource_directory", lambda native: self.native if native else self.debian))
        self.backend = Mock()
        self.backend.status.return_value = {"generation": "fixture-native", "state": "running",
                                            "capabilities": [lease.CAPABILITY], "agent_control": "enabled",
                                            "control_revision": "original"}
        self.enterContext(patch.object(lease.control_state, "status", side_effect=self.backend.status))
        self.pad = self.enterContext(patch("desktop.gamepad_qa.call", return_value={"running": False}))

    def worker_result(self, worker, delivery="completed"):
        return records.result(self.root, worker, {
            "state": "ready", "delivery": delivery, "summary": "Input and visual effect checked",
            "next": "Inspect the next player's board",
        })["id"]

    def cli(self, *args):
        parser = argparse.ArgumentParser()
        add_desktop_subparser(parser.add_subparsers())
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = run_desktop_command(parser.parse_args(["desktop", "team", *map(str, args)]))
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(len(stdout.getvalue().splitlines()), 1)
        report = json.loads(stdout.getvalue())
        self.assertEqual(report["schema_version"], 1)
        return code, report

    def packet_spec(self, **result_fields):
        path = self.parent / "packet.json"
        write_json_atomic(str(path), {
            "observation": {"updates": {"shared": "Round 11", "p1": "Host Ready", "p2": "Guest unready"}},
            "result": {"state": "ready", "delivery": "completed", "summary": "Host Ready",
                       "next": "Inspect the guest shop", **result_fields},
        })
        return path

    def claim(self, worker="p1", **options):
        return lease.claim(self.root, options.get("resource", "couch"), worker,
                           native=options.get("native", True), backend=self.backend)

    def request(self, action, owner, *, channel="helper", callback=None, **kwargs):
        payload = {"action": action, **kwargs}
        if owner:
            with patch.dict(os.environ, {lease.LEASE_ENV: owner["lease_file"]}):
                payload = lease.wire_request(payload)
        call = callback or (lambda message: self.fail(f"Unexpected dispatch: {message['action']}"))
        return lease.dispatch(self.native, payload, self.backend.status.return_value["generation"], call,
                              channel=channel)

    def transfer(self, action, current, worker, result, *, credential=None, epoch=None):
        return lease.transition(action, native=True, backend=self.backend,
                                epoch=epoch or current["epoch"], worker=worker,
                                credential=credential or current["lease_file"], result=result,
                                note="Observed released controls and recorded the effect")

    def test_worker_brief_and_seat_scoped_pending_decisions(self):
        brief = records.object_file(self.briefs["p1"])
        self.assertEqual(brief["watches"], ["shared", "p1"])
        self.assertEqual(brief["view_argv"], ["basaltw", "desktop", "team", "view", str(self.root), "p1", "--json"])
        self.assertEqual(brief["instructions"][0]["total_characters"], 14)
        self.assertEqual(records.object_file(self.briefs["observer"])["resource"], None)
        image = self.parent / "pane.png"
        crop = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        image.write_bytes(crop)
        first = records.observe(self.root, "coordinator", "initial", {
            "updates": {"shared": "Round 11", "p1": "Host shop open", "p2": "Guest Ready"},
            "views": {"p2": [str(image)]},
        })
        image.write_bytes(b"rewritten source")
        guest = records.view(self.root, "p2")
        self.assertEqual(guest["summaries"], {"shared": "Round 11", "p2": "Guest Ready"})
        self.assertEqual(Path(guest["views"][0]["artifact"]).read_bytes(), crop)
        self.assertEqual(records.view(self.root, "p1")["views"], [])
        decision = records.decide(self.root, "p2", first["id"], {
            "proposal": "Keep Ready", "assumptions": ["No received card reopens shop"],
        })
        host = records.observe(self.root, "p1", first["id"], {"updates": {"p1": "Host bought a card"}})
        self.assertTrue(records.check(self.root, decision["id"])["current"])
        with self.assertRaisesRegex(ValueError, "head changed"):
            records.observe(self.root, "p2", first["id"], {"updates": {"p2": "Old sample"}})
        reopened = records.observe(self.root, "p1", host["id"], {
            "updates": {"p1": "Sent a card", "p2": "Received card and shop reopened"},
        })
        self.assertEqual(records.check(self.root, decision["id"])["stale_scopes"], ["p2"])
        with self.assertRaisesRegex(ValueError, "fresh observation"):
            records.decide(self.root, "p2", first["id"], {"proposal": "Keep Ready"})
        self.assertEqual(records.view(self.root, "p2")["id"], reopened["id"])
        result = self.worker_result("p2")
        self.assertEqual(records.results(self.root, "000000", "p2")["results"][0]["id"], result)
        self.assertEqual(records.results(self.root, result)["results"], [])

    def test_addressed_view_is_visible_without_changing_the_readers_dependencies(self):
        first = records.observe(self.root, "coordinator", "initial", {
            "updates": {"shared": "Round 11", "p2": "Guest Ready"},
        })
        decision = records.decide(self.root, "observer", first["id"], {"proposal": "Guest stays Ready"})
        image = self.parent / "pane.png"
        image.write_bytes(bytes.fromhex("89504e470d0a1a0a0000000d494844520000000100000001"))
        host = records.observe(self.root, "p1", first["id"], {
            "updates": {"p1": "Host bought a card"}, "views": {"observer": [str(image)]},
        })
        observer = records.view(self.root, "observer")
        self.assertEqual(observer["summaries"], first["updates"])
        self.assertEqual(observer["views"][0]["observation"], host["id"])
        self.assertEqual(records.view(self.root, "p2")["views"], [])
        self.assertEqual(records.view(self.root, "observer", first["id"])["views"], [])
        self.assertTrue(records.check(self.root, decision["id"])["current"])

    def test_publish_cli_links_a_view_and_result_usable_for_handoff(self):
        owner = self.claim()
        attachment = self.parent / "action receipt.json"
        attachment.write_text('{"delivery": "completed"}', encoding="utf-8")
        packet = self.packet_spec(evidence=[str(attachment)])
        code, published = self.cli("publish", self.root, "p1", "--after", "initial", "--spec", packet)
        self.assertEqual(code, 0, published)
        self.assertTrue(published["ok"])
        self.assertEqual({item["kind"] for item in published["artifacts"]}, {"team_observation", "team_result"})
        observation, result_id = published["observation"]["id"], published["result"]["id"]
        code, shown = self.cli("result-show", self.root, result_id, "--json")
        self.assertEqual(code, 0, shown)
        self.assertEqual(shown["result"]["observation"], observation)
        self.assertEqual(shown["result"]["artifact"], published["result"]["artifact"])
        attached = shown["artifacts"][1]
        self.assertEqual((attached["kind"], attached["media_type"]), ("team_evidence", "application/json"))
        attachment.unlink()
        self.assertEqual(attached["sha256"], records.file_digest(Path(attached["path"])))
        code, view = self.cli("view", self.root, "p2", "--observation", observation)
        self.assertEqual((code, view["id"]), (0, observation))
        self.assertEqual(self.transfer("handoff", owner, "p2", result_id)["epoch"], 2)

    def test_publish_cli_rejects_attachment_before_either_record_is_visible(self):
        owner = self.claim()
        packet = self.packet_spec(evidence=[str(self.parent / "$literal.json")])
        code, report = self.cli("publish", self.root, "p1", "--after", "initial", "--spec", packet, "--json")
        self.assertEqual((code, report["issue"], report["stage"], report["effect"]),
                         (2, "invalid_input", "stage_result", "none"))
        self.assertEqual(report["artifacts"], [])
        self.assertEqual(records.view(self.root, "p2")["id"], "initial")
        self.assertEqual(records.results(self.root, "000000")["results"], [])
        self.assertEqual(lease.status(native=True)["epoch"], owner["epoch"])
        code, missing = self.cli("result-show", self.root, "000001")
        self.assertEqual((code, missing["issue"]), (1, "result_not_found"))

    def test_publish_cli_reports_current_head_on_conflict(self):
        first = records.observe(self.root, "coordinator", "initial", {"updates": {"shared": "Round 11"}})
        packet = self.packet_spec()
        code, conflict = self.cli("publish", self.root, "p1", "--after", "initial", "--spec", packet)
        self.assertEqual((code, conflict["issue"], conflict["effect"], conflict["head"]),
                         (1, "observation_conflict", "none", first["id"]))
        self.assertEqual(records.results(self.root, "000000")["results"], [])

    def test_publish_cli_retains_visible_records_after_failed_commit(self):
        commit = records.rename_path_durable
        for index, after_rename in enumerate((False, True), start=1):
            def fail_result(source, destination):
                if Path(destination).parent.name != "results" or after_rename:
                    commit(source, destination)
                if Path(destination).parent.name == "results":
                    raise OSError("simulated durable publication failure")

            with self.subTest(after_rename=after_rename), patch.object(records, "rename_path_durable", fail_result):
                after = "initial" if index == 1 else "000001"
                code, partial = self.cli("publish", self.root, "p1", "--after", after, "--spec", self.packet_spec())
                self.assertEqual((code, partial["stage"], partial["effect"]),
                                 (1, "publish_result", "unknown" if after_rename else "partial"))
                self.assertEqual(records.view(self.root, "p2")["id"], partial["observation"]["id"])
                self.assertEqual("result" in partial, after_rename)
                if after_rename:
                    _, shown = self.cli("result-show", self.root, partial["result"]["id"])
                    self.assertEqual(shown["result"]["observation"], partial["observation"]["id"])
                else:
                    self.assertEqual(records.results(self.root, "000000")["results"], [])

    def test_keyboard_gamepad_and_handoff_share_one_boundary(self):
        p1 = self.claim()
        with self.assertRaises(lease.LeaseRejected):
            self.request("screenshot", None)
        early = lease.dispatch_helper(self.native, {"action": "input"}, "fixture-native", Mock())
        self.assertEqual(early["input_delivery"], "not-sent")
        self.request("screenshot", p1, callback=lambda payload: {"observation_id": "from-p1"})
        result = self.worker_result("p1")

        def active_input(payload):
            self.assertNotIn("team_lease_token", payload)
            with self.assertRaises(records.TeamBusy):
                self.transfer("handoff", p1, "p2", result)
            with self.assertRaises(records.TeamBusy):
                self.request("press", p1, channel="pad", observation={"observation_id": "from-p1"})
            return {"input_delivery": "completed"}

        acknowledged = self.request("input", p1, observation_id="from-p1", callback=active_input)
        self.assertEqual(acknowledged["team_lease"]["owner"], "p1")
        with self.assertRaisesRegex(ValueError, "after the last input"):
            self.transfer("handoff", p1, "p2", result)
        p2 = self.transfer("handoff", p1, "p2", self.worker_result("p1"))
        self.assertEqual((p2["owner"], p2["epoch"]), ("p2", 2))
        with self.assertRaises(lease.LeaseRejected):
            self.request("screenshot", p1)
        with self.assertRaisesRegex(lease.LeaseRejected, "fresh frame"):
            self.request("press", p2, channel="pad", observation={"observation_id": "from-p1"})
        self.request("screenshot", p2, callback=lambda payload: {"observation_id": "from-p2"})
        pad = self.request("press", p2, channel="pad", observation={"observation_id": "from-p2"},
                           callback=lambda payload: {"delivery": "completed", "neutralized": True})
        self.assertEqual(pad["team_lease"]["epoch"], 2)
        with self.assertRaisesRegex(lease.LeaseRejected, "fresh frame"):
            self.request("input", p2, observation_id="from-p2")
        self.transfer("release", p2, None, self.worker_result("p2"))
        self.assertEqual(lease.status(native=True)["state"], "inactive")
        self.assertEqual(self.request("screenshot", None, callback=lambda payload: {"legacy": True}), {"legacy": True})

    def test_unknown_input_requires_new_coordinator_result_and_recovery(self):
        old_result = self.worker_result("coordinator")
        p1 = self.claim()
        self.request("screenshot", p1, callback=lambda payload: {"observation_id": "before"})
        self.request("press", p1, channel="pad", observation={"observation_id": "before"},
                     callback=lambda payload: {"delivery": "unknown", "neutralized": True})
        self.assertEqual(lease.status(native=True)["pending_input"]["epoch"], 1)
        with self.assertRaisesRegex(lease.LeaseRejected, "recovery"):
            self.transfer("handoff", p1, "p2", self.worker_result("p1"))
        with self.assertRaisesRegex(ValueError, "ownership epoch"):
            self.transfer("recover", p1, "coordinator", old_result, credential=p1["recovery_file"])
        with self.assertRaisesRegex(lease.LeaseRejected, "uncertain"):
            self.transfer("recover", p1, "coordinator", self.worker_result("coordinator", "unknown"),
                          credential=p1["recovery_file"])
        self.backend.status.return_value["generation"] = "replacement"
        with self.assertRaisesRegex(lease.LeaseRejected, "helper changed"):
            self.request("screenshot", p1)
        current = self.transfer("recover", p1, "coordinator", self.worker_result("coordinator"),
                                credential=p1["recovery_file"])
        self.assertEqual(current["generation"], "replacement")
        self.assertIsNone(current["pending_input"])
        with self.assertRaisesRegex(lease.LeaseRejected, "epoch changed"):
            self.transfer("handoff", current, "p2", self.worker_result("coordinator"), epoch=1)

    def test_human_takeover_blocks_transfer_and_requires_recovery_after_handback(self):
        host = self.claim()
        handoff = self.worker_result("p1")
        self.backend.status.return_value.update(agent_control="human-override", control_revision="takeover")
        with self.assertRaisesRegex(lease.LeaseRejected, "wait for human handback"):
            self.transfer("handoff", host, "p2", handoff)
        with self.assertRaisesRegex(lease.LeaseRejected, "wait for human handback"):
            self.transfer("recover", host, "p2", self.worker_result("coordinator"), credential=host["recovery_file"])
        self.assertEqual(lease.status(native=True)["epoch"], host["epoch"])

        self.backend.status.return_value.update(agent_control="enabled", control_revision="handback")
        with self.assertRaisesRegex(lease.LeaseRejected, "coordinator recovery"):
            self.transfer("handoff", host, "p2", handoff)
        self.request("screenshot", host, callback=lambda payload: {"observation_id": "reconciled"})
        inject = Mock(return_value={"input_delivery": "completed"})
        with self.assertRaisesRegex(lease.LeaseRejected, "coordinator recovery"):
            self.request("input", host, observation_id="reconciled", callback=inject)
        inject.assert_not_called()

        guest = self.transfer("recover", host, "p2", self.worker_result("coordinator"),
                              credential=host["recovery_file"])
        self.assertEqual((guest["owner"], guest["epoch"]), ("p2", host["epoch"] + 1))
        with self.assertRaisesRegex(lease.LeaseRejected, "another worker"):
            self.request("input", host, observation_id="reconciled", callback=inject)
        with self.assertRaisesRegex(lease.LeaseRejected, "fresh frame"):
            self.request("input", guest, observation_id="reconciled", callback=inject)
        inject.assert_not_called()
        self.request("screenshot", guest, callback=lambda payload: {"observation_id": "new-epoch"})
        self.request("input", guest, observation_id="new-epoch", callback=inject)
        inject.assert_called_once()

    def test_coordinator_recovers_lost_reply_only_for_current_completed_transfer(self):
        host = self.claim()
        result = self.worker_result("p1")
        guest = self.transfer("handoff", host, "p2", result)
        native_status = lease.status(native=True)
        self.assertNotIn("lease_file", native_status)
        self.assertNotIn("recovery_file", native_status)

        def receipt(epoch=2, credential=host["recovery_file"], result_id=result):
            return lease.receipt(native=True, epoch=epoch, credential=credential, result=result_id)

        self.assertEqual(receipt(), guest)
        self.assertEqual(lease.status(native=True), native_status)
        with self.assertRaisesRegex(lease.LeaseRejected, "recovery credential"):
            receipt(credential=guest["lease_file"])
        with self.assertRaisesRegex(lease.LeaseRejected, "No matching current"):
            receipt(result_id="000888")
        self.request("screenshot", guest, callback=lambda payload: {"observation_id": "guest"})
        self.request("press", guest, channel="pad", observation={"observation_id": "guest"},
                     callback=lambda payload: {"delivery": "unknown", "neutralized": True})
        with self.assertRaisesRegex(lease.LeaseRejected, "uncertain"):
            receipt()
        latest_result = self.worker_result("coordinator")
        recovered = self.transfer("recover", guest, "coordinator", latest_result, credential=host["recovery_file"])
        self.assertEqual(receipt(epoch=3, result_id=latest_result), recovered)
        with self.assertRaisesRegex(lease.LeaseRejected, "No matching current"):
            receipt()
        Path(recovered["lease_file"]).unlink()
        with self.assertRaisesRegex(lease.LeaseRejected, "unavailable"):
            receipt(epoch=3, result_id=latest_result)

    def test_capability_and_independent_resource(self):
        self.backend.status.return_value["capabilities"] = []
        with self.assertRaisesRegex(lease.LeaseRejected, "running desktop helper"):
            self.claim()
        self.backend.status.return_value["capabilities"] = [lease.CAPABILITY]
        self.pad.return_value = {"running": True}
        with self.assertRaisesRegex(lease.LeaseRejected, "running gamepad"):
            self.claim()
        self.pad.return_value = {"running": False}
        self.claim()
        with self.assertRaisesRegex(ValueError, "Worker or resource"):
            self.claim("observer")
        with self.assertRaisesRegex(lease.LeaseRejected, "already assigned"):
            self.claim("p2")
        with records.locked(self.native, "team-resource.lock", nonblocking=True):
            lab = self.claim("lab", resource="lab", native=False)
        self.assertEqual(lab["owner"], "lab")
        self.assertEqual(lease.status(native=True)["owner"], "p1")

    def test_parallel_workers_publish_distinct_results(self):
        with ThreadPoolExecutor(max_workers=3) as pool:
            ids = list(pool.map(self.worker_result, ("observer", "p1", "p2")))
        self.assertEqual(sorted(ids), ["000001", "000002", "000003"])
        outputs = records.results(self.root, "000001")
        self.assertEqual([row["id"] for row in outputs["results"]], ["000002", "000003"])
        self.assertEqual(outputs["cursor"], "000003")

    def test_attachment_rejection_identifies_the_field_and_preserves_ownership(self):
        owner = self.claim()
        path = str(self.parent / "evidence.json")
        spec = {"state": "ready", "summary": "Awaiting next seat", "next": "Inspect the board"}
        with self.assertRaisesRegex(ValueError, "Result evidence accepts at most 8 files; received 9"):
            records.result(self.root, "p1", {**spec, "evidence": [path] * 9})
        with self.assertRaisesRegex(ValueError, "Result evidence file 2 must be an absolute path"):
            records.result(self.root, "p1", {**spec, "evidence": [path, "relative.md"]})
        with self.assertRaisesRegex(ValueError, "View list for p2 accepts at most 4 files; received 5"):
            records.observe(self.root, "p1", "initial", {
                "updates": {"shared": "Opening shop"}, "views": {"p2": [str(self.parent / "pane.png")] * 5},
            })
        self.assertEqual(records.view(self.root, "p2")["id"], "initial")
        self.assertEqual(records.results(self.root, "000000")["results"], [])
        self.assertEqual(lease.status(native=True)["epoch"], owner["epoch"])

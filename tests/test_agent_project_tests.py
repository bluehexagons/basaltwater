"""Shared project runner contracts, with no real project, Node or desktop launches."""

from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from lib.manifest_init import add_project_manifest_subparser, run_project_manifest_command
from lib.project_tests import changed, checkouts, encounters, queue


class ProjectTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(queue, "store", return_value=self.root))

    def cli(self, *arguments):
        parser = argparse.ArgumentParser()
        add_project_manifest_subparser(parser.add_subparsers(required=True))
        args = parser.parse_args(["manifest", *arguments, "--json"])
        with redirect_stdout(io.StringIO()) as output:
            status = run_project_manifest_command(args)
        return status, json.loads(output.getvalue())

    def test_group_resolves_primary_siblings_and_explicit_override(self):
        worktree = self.root / "isolated"
        primary = self.root / "repos/game"
        animator = self.root / "alternate editor"
        translations = primary.parent / "antistatic-translations"
        for role, path in zip(checkouts.PROJECTS, (worktree, animator, translations)):
            path.mkdir(parents=True)
            name, files = checkouts.PROJECTS[role]
            (path / "package.json").write_text(json.dumps({"name": name, "version": "2"}))
            for file in [*files, ".nvmrc"]:
                (path / file).parent.mkdir(exist_ok=True)
                (path / file).touch()
        installed = worktree / "node_modules" / checkouts.CATALOG
        installed.mkdir(parents=True)
        (installed / "package.json").write_text(json.dumps({"name": checkouts.CATALOG, "version": "1"}))

        def git(path, command, *args):
            if command == "worktree":
                return f"worktree {primary}\0"
            if command == "status":
                return " M en.ftl" if path == translations else ""
            return str(path)

        def check(path, required_files):
            return {"commit": "a" * 40, "required_files": required_files}

        node = {"healthy": True, "selection": {"executable": "/bin/node"}, "tools": {"node": "26", "npm": "11"}}
        with patch.object(checkouts, "git", git), patch.object(checkouts, "check_t3_worktree", check), \
                patch.object(checkouts, "inspect_project_node", return_value=node):
            args = ["check-t3-worktree", str(worktree), "--animator", str(animator)]
            status, result = self.cli(*args)
            self.assertEqual(status, 0)
            self.assertFalse(result["catalog_matches_version"])
            self.assertEqual(result["checkouts"]["animator"]["path"], str(animator))
            self.assertTrue(result["checkouts"]["translations"]["dirty"])
            self.assertEqual(result["checkouts"]["game"]["installed_catalog"], "1")
            self.assertEqual(self.cli(*args, "--ref", "main")[0], 2)
            self.assertEqual(self.cli(*args, "--translations", str(animator))[0], 2)

    def test_input_identity_covers_bytes_names_deletions_permissions_and_runtime(self):
        source = self.root / "script"
        source.write_text("one")
        node = self.root / "node"
        node.write_text("tool")
        (self.root / "npm").write_text("npm")
        modules = self.root / "node_modules"
        modules.mkdir()
        info = {"node": str(node), "npm_version": "11"}
        self.enterContext(patch.object(checkouts, "git", return_value="script\0"))

        def key(argv="test", env="1"):
            return checkouts.inputs(self.root, info, [argv], {"SETTING": env})

        original = key()
        self.assertNotEqual(original, key(argv="other"))
        self.assertNotEqual(original, key(env="2"))
        source.write_text("two")
        self.assertNotEqual(original, key())
        source.write_text("one")
        source.chmod(0o700)
        self.assertNotEqual(original, key())
        source.chmod(0o600)
        self.assertEqual(original, key())
        (modules / "dependency").write_text("changed")
        self.assertNotEqual(original, key())
        (modules / "dependency").unlink()
        (self.root / ".npmrc").write_text("ignore-scripts=true")
        self.assertNotEqual(original, key())
        (self.root / ".npmrc").unlink()
        source.unlink()
        self.assertNotEqual(original, key())
        source.symlink_to("../external")
        with self.assertRaises(ValueError):
            key()

    def test_only_verified_matching_success_can_be_reused(self):
        log = self.root / "gate.log"
        log.write_text("ok")
        old = dict(kind="changed", report=str(self.root / "report.json"), boot="b", inputs={"source": "a"},
                   state="passed", finished=time.time() - 1, plan_hash="p", exit_code=0,
                   evidence={"gate.log": checkouts.file_hash(log)})
        row = dict(old, created=time.time())
        self.assertFalse(changed.reusable(old, row, False))
        self.assertTrue(changed.reusable(old, row, True))
        self.assertTrue(changed.reusable(old, dict(row, created=0), False))
        for update in (dict(inputs={}), dict(plan_hash="x"), dict(boot="a"), dict(state="failed"),
                       dict(exit_code=1), dict(finished=0), dict(evidence={})):
            self.assertFalse(changed.reusable({**old, **update}, row, True))
        log.write_text("damaged")
        self.assertFalse(changed.reusable(old, row, True))

    def test_owner_runs_plan_then_gate_and_reuses_without_a_second_gate(self):
        self.enterContext(patch.object(queue, "git", return_value=str(self.root)))
        self.enterContext(patch.object(queue, "headroom", return_value={"cpu_budget": 1}))
        self.enterContext(patch.object(queue, "adopt_children"))
        self.enterContext(patch.object(queue, "drain"))
        self.enterContext(patch.object(checkouts, "checkout", return_value=self.root))
        self.enterContext(patch.object(changed, "inspect_checkout", return_value={"node": "/bin/node"}))
        self.enterContext(patch.object(changed, "inputs", return_value={"source": "s"}))
        calls = []

        def execute(argv, **options):
            calls.append(argv)
            options["on_output"]("suite")
            if "--report" in argv:
                Path(argv[-1]).write_text("{}")
            with (self.root / "antistatic-tests.lock").open() as lock:
                self.assertFalse(queue.claim(lock))
            return 0

        with patch.object(queue, "run_streamed", execute), redirect_stderr(io.StringIO()):
            request = ("tests", "changed", "--path", "file with spaces")
            _, first = self.cli(*request)
            _, second = self.cli(*request, "--reuse")
            _, third = self.cli(*request, "--fresh")
        self.assertEqual(first["state"], "passed")
        self.assertEqual(second["reused_from"], first["id"])
        self.assertEqual(third["state"], "passed")
        self.assertEqual(len(calls), 5)
        self.assertEqual(calls[0][-2:], ["file with spaces", "--list"])
        self.assertEqual(self.cli("tests", "wait", first["id"])[0], 0)
        self.assertEqual(len(self.cli("tests", "status")[1]["runs"]), 3)

    def test_capacity_and_standalone_lock_keep_one_queue_ticket(self):
        self.enterContext(patch.object(queue, "git", return_value=str(self.root)))
        self.enterContext(patch.object(queue, "adopt_children"))
        self.enterContext(patch.object(queue, "drain"))
        self.enterContext(patch.object(queue, "headroom", side_effect=[queue.CapacityBusy("memory"), {}, {}]))
        observations = []
        with (self.root / "antistatic-tests.lock").open("a") as lock:
            self.assertTrue(queue.claim(lock))

            def observe(_):
                row, = queue.records(self.root)
                observations.append((row["ticket"], row["state"], row["waiting_for"]))
                if len(observations) == 2:
                    lock.close()
                self.assertLessEqual(len(observations), 2)

            with patch.object(queue.time, "sleep", observe), redirect_stderr(io.StringIO()):
                result = queue.submit(self.root, self.root, "changed", lambda *_: {"state": "passed"}, timeout=10)
        self.assertEqual(observations, [(1, "queued", "memory"), (1, "queued", "standalone game lock")])
        self.assertEqual(result["state"], "passed")

    def test_cancelled_gate_drains_before_releasing_its_slot(self):
        self.enterContext(patch.object(queue, "git", return_value=str(self.root)))
        self.enterContext(patch.object(queue, "adopt_children"))
        self.enterContext(patch.object(queue, "headroom", return_value={}))
        self.enterContext(redirect_stderr(io.StringIO()))

        def cancel(*_):
            raise KeyboardInterrupt

        def draining():
            row, = queue.records(self.root)
            self.assertEqual(row["state"], "running")
            with (self.root / "antistatic-tests.lock").open() as lock:
                self.assertFalse(queue.claim(lock))

        with patch.object(queue, "drain", side_effect=draining) as drain:
            result = queue.submit(self.root, self.root, "changed", cancel, timeout=10)
            drain.assert_called_once()
        self.assertEqual(queue.read(self.root, result["id"])["state"], "interrupted")

    def test_lost_owners_and_waiter_timeout(self):
        identifier = "a" * 32
        directory = self.root / identifier
        directory.mkdir(mode=0o700)
        record = dict(id=identifier, report=str(directory / "report.json"), boot="current", ticket=1)
        with (directory / "owner").open("x") as owner:
            self.assertTrue(queue.claim(owner))
            queue.publish(record, state="running")
            with patch.object(queue.time, "monotonic", side_effect=[0, 2]):
                status, result = self.cli("tests", "wait", identifier, "--timeout", "1")
            self.assertEqual((status, result["state"]), (124, "running"))
        with patch.object(queue, "boot", return_value="current"):
            self.assertEqual(queue.read(self.root, identifier)["state"], "cleanup-uncertain")
        with patch.object(queue, "boot", return_value="next"):
            self.assertEqual(queue.read(self.root, identifier)["state"], "interrupted")
        queue.publish(record, state="queued")
        self.assertEqual(self.cli("tests", "status", identifier)[1]["state"], "interrupted")
        self.assertEqual(self.cli("tests", "wait", identifier)[0], 1)
        self.assertEqual(self.cli("tests", "status", "../invalid")[0], 2)

    def test_draft_copies_only_data_and_cleans_up(self):
        env = {}
        for name in ("en.ftl", "de.ftl", "index.js"):
            (self.root / name).write_text(name)
        with encounters.catalogs(self.root, "de", env) as draft:
            self.assertEqual((draft / "de.ftl").read_text(), "de.ftl")
            self.assertFalse((draft / "index.js").exists())
            self.assertEqual(env["ANTISTATIC_HEADLESS_LOCALE"], "de")
        self.assertFalse(draft.exists())
        self.assertEqual((self.root / "de.ftl").read_text(), "de.ftl")

    def test_playback_uses_explicit_game_and_checks_actual_outcome(self):
        case = dict(players=["Scout"], difficulty="easy", steps=[], expect="won", encounter="gate", capture=False)
        path = self.root / "encounters.json"
        path.write_text(json.dumps(dict(version=1, cases={"pilot": case})))
        self.assertEqual(encounters.recipes(path, []), {"pilot": case})
        with self.assertRaises(ValueError):
            encounters.recipes(path, ["missing"])
        projects = {"animator": {"node": "/bin/node", "path": "/editor"},
                    "game": {"path": "/game tree", "commit": "abc"}}

        def launch(argv, **kwargs):
            self.assertEqual(argv[argv.index("--game") + 1], "/game tree")
            self.assertEqual(json.loads(kwargs["input_data"]), case)
            out = Path(argv[-1])
            out.mkdir()
            (out / "run.json").write_text(json.dumps(dict(ok=True, scenario=case, frame=2, outcome="lost",
                                                          progress={"id": "gate"})))
            reproduction = {"revision": "abc", "dataPolicy": "isolated"}
            (out / "transcript.ndjson").write_text(json.dumps({"ready": {"reproduction": reproduction}}))
            return 0

        with patch.object(queue, "run_streamed", launch):
            result = encounters.play(self.root, "pilot", case, projects, {}, None, True)
        self.assertFalse(result["passed"])
        self.assertEqual(result["outcome"], "lost")
        self.assertTrue(Path(result["transcript"]).is_file())

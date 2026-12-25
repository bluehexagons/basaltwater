"""Approved Debian additions survive controller disconnection and retain the reviewed scope."""

from __future__ import annotations

import argparse
from contextlib import ExitStack, nullcontext, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from common.service_tools import software_install
from common.service_tools.privilege_approval import render_request
from common.service_tools.privilege_broker import Broker
from lib.agent.software import add_software_parser, run_software, synchronize
from lib.apt_sources import official_debian_mirror
from lib.cache import get_cache_path_for_host, load_setup_command, save_setup_command
from lib.config import SetupConfig
from lib.privilege_execution import ExecutionResult
from lib.software_requests import apt_plan, save_selection, selection


class SoftwareApprovalTests(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.dict(os.environ, BASALTWATER_WORKSPACE=str(self.root)))
        stack.enter_context(patch("lib.concurrency._lock_root", return_value=str(self.root)))
        self.target = "vm.example"
        save_setup_command(SetupConfig(host=self.target, system_type="agent_vm", username="agent", tags=["work"]))
        self.policy = {"version": 1, "machine": "a" * 32, "origin": "https://vm.example:9444",
                       "requester_uid": 1000, "ttl_seconds": 86400, "services": {}, "reboot": "approve"}
        self.runner = Mock(return_value=ExecutionResult("succeeded", exit_code=0))
        self.broker = self.open()
        self.addCleanup(lambda: self.broker.db.close())
        info = {"profile": "agent_vm", "username": "agent", "digest": "f"*64, "package_digest": "c"*64,
                "changes": 1, "packages": [{"package": "jupyterlab", "version": "1", "sources": ["debian"]}],
                "requested": ["jupyterlab"]}
        self.review = stack.enter_context(patch("lib.software_requests.reviewed_install",
                                   return_value=(info, ["/usr/bin/true"], "Install reviewed packages")))
        self.params = dict(kind="flag", name="jupyterlab", scope="saved")

    def open(self):
        return Broker(str(self.root / "requests.db"), lambda: self.policy, self.runner)

    def request(self):
        return self.broker.request(1000, "software.install", self.params, "Load the notebook")

    def approve(self, item):
        self.broker.decide(item["id"], item["digest"], True, "operator")
        self.assertEqual(self.broker.execute_next(), item["plan"]["parameters"]["scope"] == "temporary")

    def rpc(self, msg):
        return self.broker.dispatch(msg, 0)

    def test_saved_flag_requires_controller_and_survives_interrupted_acknowledgement(self):
        request = self.request()
        self.assertIn("Inspect the complete transaction", render_request(request, "token"))
        self.assertFalse(self.rpc({"action": "software-queue"})["requests"])
        self.approve(request)
        self.assertEqual(self.broker.status(request["id"])["state"], "awaiting_controller")
        self.assertFalse(self.broker.execute_next())
        self.runner.assert_not_called()
        def disconnected(msg):
            if msg["action"] == "software-saved":
                raise ConnectionError("lost controller connection")
            return self.rpc(msg)
        with self.assertRaises(ConnectionError):
            synchronize(self.target, None, rpc=disconnected)
        self.assertTrue(load_setup_command(self.target).install_jupyterlab)
        self.broker.db.close()
        self.broker = self.open()
        self.assertEqual(self.broker.status(request["id"])["state"], "saving")
        self.assertEqual(synchronize(self.target, None, rpc=self.rpc), [request["id"]])
        self.assertTrue(self.broker.execute_next())
        final = self.broker.status(request["id"])
        self.assertTrue(final["saved_for_rebuild"] and final["applied"])
        self.assertFalse(self.broker.execute_next())
        self.runner.assert_called_once()
        self.assertEqual(load_setup_command(self.target).tags, ["work"])

    def test_cannot_ack_without_controller_claim_and_exact_identity(self):
        item = self.request()
        ack = {"action": "software-saved", "id": item["id"], "digest": item["digest"]}
        for uid in (0, 1000):
            with self.assertRaises((PermissionError, ValueError)):
                self.broker.dispatch(ack, uid)
        self.approve(item)
        with self.assertRaises(PermissionError):
            self.broker.dispatch({**ack, "action": "software-claim"}, 1000)
        with self.assertRaises(ValueError):
            self.rpc({**ack, "action": "software-claim", "digest": "0"*64})
        with self.assertRaises(ValueError):
            self.rpc(ack)
        self.broker.cancel(item["id"], 1000)
        self.assertEqual(synchronize(self.target, None, rpc=self.rpc), [])
        self.assertFalse(load_setup_command(self.target).install_jupyterlab)

    def test_requester_can_recover_an_id_without_listing_another_accounts_work(self):
        first, second = self.request(), self.request()
        with self.broker.db:
            self.broker.db.execute("UPDATE requests SET uid=1001 WHERE id=?", (second["id"],))
        rows = self.broker.dispatch({"action": "owned-requests"}, 1000)["requests"]
        self.assertEqual([row["id"] for row in rows], [first["id"]])
        self.assertEqual(rows[0]["target"], "jupyterlab")
        self.assertNotIn("plan", rows[0])
        self.assertNotIn("reason", rows[0])
        with self.assertRaises(PermissionError):
            self.broker.dispatch({"action": "owned-requests"}, 1001)

    def test_cancelled_queue_item_does_not_block_later_sync(self):
        cancelled = self.request()
        self.approve(cancelled)
        self.params = dict(kind="apt", name="hello", scope="saved")
        current = self.request()
        self.approve(current)

        def rpc(message):
            result = self.rpc(message)
            if message["action"] == "software-queue":
                self.broker.cancel(cancelled["id"], 1000)
            return result

        self.assertEqual(synchronize(self.target, None, rpc=rpc), [current["id"]])
        self.assertEqual(self.broker.status(cancelled["id"])["state"], "cancelled")
        self.assertFalse(load_setup_command(self.target).install_jupyterlab)
        self.assertEqual(load_setup_command(self.target).apt_packages, ["hello"])

    def test_repeated_save_ack_returns_receipt_without_replaying_installation(self):
        item = self.request()
        self.approve(item)
        synchronize(self.target, None, rpc=self.rpc)
        self.assertTrue(self.broker.execute_next())
        ack = self.rpc({"action": "software-saved", "id": item["id"], "digest": item["digest"]})
        self.assertTrue(ack["saved_for_rebuild"])
        self.assertEqual(ack["state"], "succeeded")
        self.assertFalse(self.broker.execute_next())
        self.runner.assert_called_once()

    def test_package_drift_before_or_after_save_is_visible(self):
        item = self.request()
        self.approve(item)
        self.review.side_effect = ValueError("package unavailable")
        self.assertEqual(synchronize(self.target, None, rpc=self.rpc), [])
        self.assertEqual(self.broker.status(item["id"])["state"], "invalidated")
        self.review.side_effect = None
        item = self.request()
        self.approve(item)
        synchronize(self.target, None, rpc=self.rpc)
        self.review.side_effect = ValueError("package unavailable")
        self.broker.execute_next()
        outcome = self.broker.status(item["id"])
        self.assertEqual(outcome["state"], "invalidated")
        self.assertTrue(outcome["saved_for_rebuild"])
        self.assertFalse(outcome["applied"])
        self.runner.assert_not_called()

    def test_temporary_install_never_enters_rebuild_configuration(self):
        self.params["scope"] = "temporary"
        self.params["runtime_seconds"] = 7200
        item = self.request()
        self.assertEqual(item["plan"]["runtime_seconds"], 7200)
        self.approve(item)
        outcome = self.broker.status(item["id"])
        self.assertTrue(outcome["applied"])
        self.assertFalse(outcome["saved_for_rebuild"])
        self.assertEqual(synchronize(self.target, None, rpc=self.rpc), [])
        self.assertFalse(load_setup_command(self.target).install_jupyterlab)

    def test_controller_record_merges_latest_selection_and_checks_username(self):
        from lib.cache import record_software_selection
        params = dict(kind="apt", name="hello", scope="saved")
        for name in ("hello", "shellcheck", "hello"):
            record_software_selection(self.target, "agent_vm", "agent", {**params, "name": name})
        record = json.loads(Path(get_cache_path_for_host(self.target)).read_text())
        self.assertEqual(record["args"]["apt_packages"], ["hello", "shellcheck"])
        self.assertEqual(record["tags"], ["work"])
        with self.assertRaises(ValueError):
            record_software_selection(self.target, "agent_vm", "different-user", params)

    def test_completed_setup_preserves_approval_saved_while_it_was_running(self):
        from lib.cache import record_software_selection
        earlier = load_setup_command(self.target)
        with patch("lib.cache.time.time", return_value=150):
            record_software_selection(self.target, "agent_vm", "agent", self.params)
        save_setup_command(earlier, 100, 200, True)
        self.assertTrue(load_setup_command(self.target).install_jupyterlab)
        save_setup_command(earlier, 300, 400, True)
        self.assertFalse(load_setup_command(self.target).install_jupyterlab)

    def test_excludes_other_flag_types_and_package_selectors(self):
        for kind, name in [("flag", "sudo"), ("flag", "web-panel"), ("apt", "-x"), ("apt", "x*"),
                           ("apt", "../x.deb"), ("apt", "a=1.0"), ("apt", "pkg:amd64")]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                selection({**self.params, "kind": kind, "name": name})
        with self.assertRaises(ValueError):
            save_selection({"system_type": "agent_cachyos"}, self.params)
        self.policy["software"] = "deny"
        with self.assertRaises(PermissionError):
            self.request()
        self.review.assert_not_called()

    def test_cpp_package_replays_with_a_literal_native_architecture_selector(self):
        from common import common_steps
        config = SetupConfig.from_dict(self.target, "agent_vm", {"username": "agent", "apt_packages": ["g++"]})
        self.assertEqual(selection(dict(kind="apt", name="g++", scope="saved"))[1], ("g++",))
        with (patch.object(common_steps, "missing_packages", side_effect=[["g++"], []]),
              patch.object(common_steps, "run", return_value=SimpleNamespace(stdout="amd64\n")) as run):
            common_steps.install_apt_packages(config)
        self.assertIn("'?and(?exact-name(g++),?architecture(amd64))'", run.call_args.args[0])


class SoftwareCLITests(unittest.TestCase):
    def call(self, *argv):
        parser = argparse.ArgumentParser()
        add_software_parser(parser.add_subparsers())
        with redirect_stdout(io.StringIO()) as output:
            code = run_software(parser.parse_args(["software", *argv]))
        return code, json.loads(output.getvalue())

    @patch("lib.agent.software.exchange", return_value={"id": "a"*32, "state": "pending"})
    def test_flags_default_to_rebuild_and_preserve_both_time_budgets(self, exchange):
        code, result = self.call("request", "--flag", "jupyterlab", "--reason", "Notebook",
                                 "--runtime", "2h", "--review-window", "3d")
        self.assertEqual(code, 0)
        self.assertEqual(result["state"], "pending")
        message = exchange.call_args.args[0]
        self.assertEqual(message["parameters"], dict(kind="flag", name="jupyterlab", scope="saved", runtime_seconds=7200))
        self.assertEqual(message["review_seconds"], 259200)

    @patch("lib.agent.software.exchange")
    @patch("lib.agent.software.subprocess.run")
    def test_repeated_selectors_cannot_silently_drop_the_first_package(self, run, exchange):
        for args in (("plan", "--apt", "hello", "--apt", "gcr4"),
                     ("request", "--flag", "av-tools", "--flag", "gl-tools", "--reason", "Tools")):
            code, result = self.call(*args)
            self.assertEqual((code, result["issue"]), (2, "invalid_input"))
        run.assert_not_called()
        exchange.assert_not_called()

    @patch("lib.agent.software.exchange")
    def test_invalid_selector_and_already_installed_need_no_request(self, exchange):
        code, invalid = self.call("request", "--apt", "./package.deb", "--reason", "Tool")
        self.assertEqual((code, invalid["effect"]), (2, "none"))
        with patch("lib.agent.software.subprocess.run", return_value=SimpleNamespace(
                stdout='{"changes":0,"requested":["hello"]}')):
            code, result = self.call("request", "--apt", "hello", "--temporary", "--reason", "Task")
        self.assertEqual((code, result["state"]), (0, "already_installed"))
        exchange.assert_not_called()


class AptPlanTests(unittest.TestCase):
    def setUp(self):
        self.audit = self.enterContext(patch("lib.software_requests.subprocess.run",
                                             return_value=SimpleNamespace(returncode=0, stdout=b"")))
        origin = SimpleNamespace(site="deb.example", archive="stable", trusted=True, origin="Debian")
        self.version = SimpleNamespace(version="1.0", origins=[origin], size=42, sha256="f"*64)
        self.pkg = Mock(name="package", fullname="hello:amd64", installed=None, candidate=self.version,
                        is_installed=False, marked_delete=False, marked_downgrade=False)
        self.pkg.name = "hello"
        self.pkg._pkg.selected_state = 0
        cache = Mock(broken_count=0, dpkg_journal_dirty=False, required_space=12)
        self.cache = cache
        cache.__contains__ = Mock(return_value=True)
        cache.__getitem__ = Mock(return_value=self.pkg)
        cache.get_changes.return_value = [self.pkg]
        self.enterContext(patch.dict("sys.modules", apt=SimpleNamespace(Cache=lambda **kw: cache),
                                     apt_pkg=SimpleNamespace(SELSTATE_HOLD=2, CURSTATE_INSTALLED=6)))
        self.params = dict(kind="apt", name="hello", scope="saved")

    def test_digest_covers_archive_contents(self):
        _, first, rows = apt_plan(self.params)
        self.assertEqual(first["changes"], 1)
        self.assertEqual(rows[0]["sources"], ["deb.example stable"])
        self.version.sha256 = "b"*64
        self.assertNotEqual(apt_plan(self.params)[1]["digest"], first["digest"])

    def mirror_index(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (root / "mirrors").mkdir(mode=0o755)
        mirror = root / "mirrors/debian.list"
        mirror.write_text("https://deb.debian.org/debian\n")
        mirror.chmod(0o644)
        self.enterContext(patch("lib.apt_sources.official_debian_mirror",
                                side_effect=lambda uri: official_debian_mirror(uri, str(root))))
        self.version.origins[0].site = ""
        self.version._cand = SimpleNamespace(file_list=[("archive", 0)])
        index = self.cache._list.find_index.return_value
        index.is_trusted = True
        index.archive_uri.return_value = f"mirror+file:{mirror}/"
        return mirror, index

    def test_mirror_uses_matching_index_and_binds_resolved_source_to_digest(self):
        mirror, index = self.mirror_index()
        self.version.origins.insert(0, SimpleNamespace(archive="now"))
        self.version._cand.file_list.insert(0, (SimpleNamespace(not_source=True), 0))
        _, summary, rows = apt_plan(self.params)
        self.cache._list.find_index.assert_called_once_with("archive")
        self.assertEqual(rows[0]["sources"], ["mirror+file (https://deb.debian.org/debian) stable"])
        self.assertNotIn(str(mirror), json.dumps(summary))
        mirror.write_text("https://deb.debian.org/debian-security\n")
        index.archive_uri.return_value = f"mirror+file://{mirror}/"
        _, updated, rows = apt_plan(self.params)
        self.assertNotEqual(updated["digest"], summary["digest"])
        self.assertIn("debian-security", rows[0]["sources"][0])

    def test_archive_named_now_cannot_bypass_source_checks(self):
        self.version.origins.append(SimpleNamespace(archive="now", origin="Other", trusted=False))
        self.version._cand = SimpleNamespace(file_list=[("archive", 0), (SimpleNamespace(not_source=False), 0)])
        with self.assertRaisesRegex(ValueError, "trusted Debian archive"):
            apt_plan(self.params)

    def test_installed_selection_is_visible_and_rechecked_before_saving(self):
        self.pkg.installed = self.version
        self.pkg.is_installed = True
        self.pkg._pkg.current_state = 6
        self.cache.get_changes.return_value = []
        _, summary, rows = apt_plan(self.params)
        self.assertEqual(rows, [])
        self.assertEqual(summary["selected_packages"], [{
            "package": "hello:amd64", "version": "1.0", "previous": "1.0",
            "sources": ["deb.example stable"], "sha256": "f"*64,
        }])
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        saved = root / "setup.json"
        saved.write_text('{"system_type":"agent_vm","username":"operator"}')
        apt_pkg = SimpleNamespace(init=Mock(), SystemLock=nullcontext, SELSTATE_HOLD=2, CURSTATE_INSTALLED=6)
        with (patch.dict("sys.modules", apt_pkg=apt_pkg),
              patch.object(software_install, "PERSISTENT_SETUP_CONFIG_FILE", str(saved)),
              patch.object(software_install, "protected_path"),
              patch.object(software_install.os, "geteuid", return_value=0),
              patch("lib.setup_common._target_setup_lock", nullcontext),
              patch("common.service_tools.admin_job._refresh_recovery_block_reason", return_value=None)):
            preview = software_install.run("preview", self.params)
            self.assertEqual(preview["package_digest"], summary["digest"])
            self.assertNotIn("selected_packages", preview)
            self.cache.open.side_effect = lambda: setattr(self.version, "version", "2.0")
            with self.assertRaisesRegex(RuntimeError, "differ from the reviewed transaction"):
                software_install.run("apply", self.params, preview["digest"])
        self.cache.commit.assert_not_called()
        self.assertNotIn("apt_packages", json.loads(saved.read_text()))

    def test_mirror_does_not_excuse_untrusted_or_ambiguous_sources(self):
        mirror, index = self.mirror_index()
        for uri in ("file:/local/", "mirror+file:/outside.list/", "mirror+file://host/other",
                    f"mirror+file:{mirror}?extra", f"mirror+file:{mirror}/../debian.list"):
            index.archive_uri.return_value = uri
            with self.subTest(uri=uri), self.assertRaises(ValueError):
                apt_plan(self.params)
        index.archive_uri.return_value = f"mirror+file:{mirror}/"
        for content in ("", "https://example.org/debian", "https://user@deb.debian.org/debian",
                        "https://deb.debian.org/debian\nhttps://deb.debian.org/debian-security"):
            mirror.write_text(content)
            with self.subTest(content=content), self.assertRaises(ValueError):
                apt_plan(self.params)
        mirror.write_text("https://deb.debian.org/debian")
        mirror.chmod(0o666)
        with self.assertRaises(ValueError):
            apt_plan(self.params)
        mirror.chmod(0o644)
        index.is_trusted = False
        with self.assertRaises(ValueError):
            apt_plan(self.params)
        index.is_trusted = True
        self.version.origins.append(SimpleNamespace(archive="stable", site="other.example",
                                                    origin="Other", trusted=True))
        with self.assertRaises(ValueError):
            apt_plan(self.params)
        self.version.origins.pop()
        self.version.sha256 = ""
        with self.assertRaises(ValueError):
            apt_plan(self.params)
        self.version.sha256 = "a" * 64
        self.cache._list.find_index.return_value = None
        with self.assertRaises(ValueError):
            apt_plan(self.params)

    def test_refuses_untrusted_origin_removal_and_held_changes(self):
        self.version.origins[0].trusted = False
        with self.assertRaises(ValueError):
            apt_plan(self.params)

        self.version.origins[0].trusted = True
        self.pkg.marked_delete = True
        with self.assertRaises(ValueError):
            apt_plan(self.params)
        self.pkg.marked_delete = False
        self.pkg._pkg.selected_state = 2
        with self.assertRaises(ValueError):
            apt_plan(self.params)

    def test_refuses_to_configure_packages_from_an_unfinished_transaction(self):
        self.audit.return_value.stdout = b"unconfigured package"
        with self.assertRaisesRegex(ValueError, "dpkg audit"):
            apt_plan(self.params)

    def test_apply_with_changes_records_apt_install_maintenance_window(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        saved = root / "setup.json"
        saved.write_text('{"system_type":"agent_vm","username":"operator"}')
        events: list[str] = []

        class _Guard:
            def __enter__(self):
                events.append("enter")

            def __exit__(self, *_exc):
                events.append("exit")

        def commit(**_kwargs):
            events.append("commit")
            self.pkg.installed = self.version
            self.pkg.is_installed = True
            self.pkg._pkg.current_state = 6
            return True

        self.cache.commit.side_effect = commit
        apt_pkg = SimpleNamespace(
            init=Mock(),
            SystemLock=nullcontext,
            SELSTATE_HOLD=2,
            CURSTATE_INSTALLED=6,
            config=SimpleNamespace(set=Mock()),
        )
        with (patch.dict("sys.modules", apt_pkg=apt_pkg),
              patch.object(software_install, "PERSISTENT_SETUP_CONFIG_FILE", str(saved)),
              patch.object(software_install, "protected_path"),
              patch.object(software_install.os, "geteuid", return_value=0),
              patch.object(software_install, "managed_maintenance_activity", return_value=_Guard()) as activity,
              patch("lib.setup_common._target_setup_lock", nullcontext),
              patch("common.service_tools.admin_job._refresh_recovery_block_reason", return_value=None)):
            preview = software_install.run("preview", self.params)
            software_install.run("apply", self.params, preview["digest"])
        activity.assert_called_once_with("apt_install")
        self.assertEqual(events, ["enter", "commit", "exit"])

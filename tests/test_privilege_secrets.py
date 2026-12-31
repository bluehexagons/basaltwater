"""Tests for who may use a stored secret, through the broker's own dispatcher."""

from __future__ import annotations

from contextlib import closing
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from common.service_tools.privilege_broker import SECRET_REQUEST_RETENTION_SECONDS, Broker, BrokerRequestRejected
from common.service_tools.privilege_secrets import LeaseRunner, SecretService
from lib import privilege_escalation
from lib.privilege_policy import MAX_MESSAGE, canonical, validate_policy
from lib.process_holder import Holder
from lib.secret_store import SecretError, SecretStore, UseLog, decode, encode
from lib.secret_tools import generate_ssh_key

ONE = Holder("t3:thread-one", "claude (T3 thread one)", "process:0:11:1")
TWO = Holder("t3:thread-two", "codex (T3 thread two)", "process:0:22:2")
SHELL = Holder("process:0:33:3", "bash (process 33)", "process:0:33:3")


class Leases:
    """Record what the runner would start and stop."""

    def __init__(self):
        self.started, self.stopped, self.failing = [], [], False

    def start(self, identifier, key, uid, process, seconds):
        if self.failing:
            raise SecretError("The key agent could not be started")
        self.started.append((identifier, uid, process, seconds))
        return f"/run/example-{identifier}/agent.sock"

    def stop(self, identifier):
        self.stopped.append(identifier)

    def stop_all(self):
        self.stopped.append("all")


class SecretCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name
        self.policy = {"version": 1, "machine": "a" * 32, "origin": "https://vm.example:9443", "requester_uid": 1000,
                       "ttl_seconds": 300, "services": {}, "reboot": "approve"}
        self.elapsed = 0.0
        self.leases, self.root_path, self.ended = Leases(), None, set()
        self.broker = Broker(os.path.join(self.directory, "state.db"), lambda: dict(self.policy), Mock(), secret_service=self.service)
        self.addCleanup(self.broker.db.close)
        self.store = self.broker.secrets.store

    def clock(self) -> float:
        return time.time() + self.elapsed

    def service(self, broker) -> SecretService:
        store = SecretStore(os.path.join(self.directory, "secrets"), clock=self.clock, protect=lambda *_a, **_k: None)
        return SecretService(store, UseLog(os.path.join(self.directory, "secrets/use.log")), submit=broker.request,
                             policy=lambda: self.policy, escalation=lambda _uid: self.root_path, leases=self.leases,
                             running=lambda key: key not in self.ended, clock=self.clock, runtime=None)

    def ask(self, call, holder=ONE, **arguments):
        message = {"action": "secrets", "call": call, "arguments": arguments}
        result = self.broker.dispatch(json.loads(canonical(message)), 1000, holder=lambda: holder)
        self.assertLessEqual(len(canonical({"ok": True, "result": result})), MAX_MESSAGE)
        return result

    def own(self, call, **arguments):
        message = {"action": "secrets", "call": call, "arguments": arguments, "actor": "owner"}
        return self.broker.dispatch(json.loads(canonical(message)), 990, approval=True)

    def refused(self, text, call, holder=ONE, **arguments):
        with self.assertRaisesRegex(BrokerRequestRejected, text):
            self.ask(call, holder, **arguments)

    def add(self, name="example/token", value="example-value", **options):
        return self.own("create", name=name, kind="value", secret={"value": encode(value)}, **options)["id"]

    def save(self, name="agent/example/token", value="agent-value", holder=ONE, **options):
        return self.ask("save", holder, name=name, kind="value", secret={"value": encode(value)}, description="Example", **options)

    def value(self, name, holder=ONE, **options) -> bytes:
        return decode(self.ask("read", holder, name=name, **options)["value"])

    def decide(self, request, approve=True) -> dict:
        self.broker.decide(request["id"], request["digest"], approve, "owner")
        self.broker.execute_next()
        return self.broker.dispatch({"action": "status", "id": request["id"]}, 1000)

    def grant(self, name, holder=ONE, target="entry", **options) -> dict:
        request = self.ask("request", holder, target=target, name=name, reason="Example work", **options)
        self.assertEqual(self.decide(request)["state"], "succeeded")
        return request


class AccessTests(SecretCase):
    def test_owner_entries_are_visible_but_need_approval(self):
        self.add(description="Example registry", attributes={"username": "robot"})
        found = self.ask("find", query="registry")["secrets"][0]
        self.assertEqual((found["access"], found["attributes"]), ("ask", {"username": "robot"}))
        self.assertNotIn("example-value", canonical(found))
        self.refused("needs approval", "read", name="example/token")
        self.grant("example/token")
        self.assertEqual(self.value("example/token"), b"example-value")
        self.assertEqual(self.ask("find", name="example/token")["secrets"][0]["access"], "now")
        self.refused("needs approval", "read", TWO, name="example/token")

    def test_denied_and_expired_access_gives_nothing(self):
        self.add()
        request = self.ask("request", target="entry", name="example/token", reason="Example work")
        self.assertEqual(self.decide(request, approve=False)["state"], "denied")
        self.refused("needs approval", "read", name="example/token")
        self.grant("example/token", seconds=60)
        self.elapsed += 60
        self.refused("needs approval", "read", name="example/token")
        self.broker.secrets.tick()
        self.assertEqual(self.broker.secrets.grants, {})

    def test_levels(self):
        self.own("group", name="example-lab", level="guarded")
        for level in ("open", "guarded", "strict", "private"):
            self.add("example/" + level, level, level=level, group="example-lab")
        names = [entry["name"] for entry in self.ask("find")["secrets"]]
        self.assertEqual(names, ["example/guarded", "example/open", "example/strict"])
        self.assertEqual(self.value("example/open"), b"open")
        self.refused("No secret is named example/private", "read", name="example/private")
        self.refused("No secret is named example/private", "request", target="entry", name="example/private", reason="Why")
        self.refused("is open", "request", target="entry", name="example/open", reason="Why")
        request = self.grant("example-lab", target="group")
        self.assertEqual([row["name"] for row in request["plan"]["secrets"]], ["example/guarded"])
        self.assertEqual(request["plan"]["omitted"], 1)
        self.refused("needs approval", "read", name="example/strict")
        self.refused("at most 1 hour", "request", target="entry", name="example/strict", reason="Why", seconds=7200)

    def test_a_strict_approval_gives_each_field_once(self):
        self.own("create", name="example/login", kind="login", level="strict",
                 secret={"password": encode("example-password"), "notes": encode("example-notes")})
        self.grant("example/login")
        self.assertEqual(self.value("example/login"), b"example-password")
        self.refused("was used", "read", name="example/login")
        self.assertEqual(self.value("example/login", field="notes"), b"example-notes")
        self.elapsed += 600
        self.refused("needs approval", "read", name="example/login")

    def test_one_time_codes_replace_their_seed(self):
        self.own("create", name="example/login", kind="login", level="open",
                 secret={"password": encode("example-password"), "totp": encode("GEZDGNBVGY3TQOJQ")})
        self.assertRegex(self.value("example/login", field="totp"), rb"\A[0-9]{6}\Z")
        self.refused("has no notes", "read", name="example/login", field="notes")

    def test_a_group_grant_covers_only_what_was_reviewed(self):
        self.own("group", name="example-lab", level="guarded")
        first, second = (self.add(f"example/{name}", name, group="example-lab") for name in ("one", "two"))
        request = self.ask("request", target="group", name="example-lab", reason="Example work")
        self.assertIn("read 2 secrets", request["plan"]["effect"])
        self.decide(request)
        self.assertEqual([self.value("example/one"), self.value("example/two")], [b"one", b"two"])
        self.add("example/three", group="example-lab")
        self.refused("needs approval", "read", name="example/three")
        self.own("update", id=first, revision=1, secret={"value": encode("new")})
        self.refused("needs approval", "read", name="example/one")
        self.own("archive", id=second)
        self.refused("No secret", "read", name="example/two")

    def test_a_change_invalidates_a_waiting_request(self):
        identifier = self.add()
        request = self.ask("request", target="entry", name="example/token", reason="Example work")
        self.own("update", id=identifier, revision=1, description="Changed after the request")
        self.assertEqual(self.decide(request)["state"], "invalidated")
        self.assertEqual(self.broker.secrets.grants, {})

    def test_use_alone_does_not_invalidate_anything(self):
        self.add()
        self.grant("example/token")
        self.value("example/token")
        self.elapsed += 7200
        self.assertEqual(self.value("example/token"), b"example-value")

    def test_account_scope_reaches_other_threads(self):
        self.add()
        request = self.grant("example/token", scope="account")
        self.assertIn("any agent of this account", request["plan"]["effect"])
        self.assertEqual(self.value("example/token", TWO), b"example-value")

    def test_access_ends_on_release_revocation_and_exit(self):
        self.add()
        for end in ("release", "revoke", "exit"):
            with self.subTest(end=end):
                self.ended.clear()
                request = self.grant("example/token", SHELL)
                self.assertEqual(self.ask("grants", SHELL)["grants"][0]["secrets"], ["example/token"])
                self.assertEqual(self.ask("release", TWO)["released"], [])
                if end == "release":
                    self.assertEqual(self.ask("release", SHELL)["released"], [request["id"]])
                elif end == "revoke":
                    self.assertEqual(self.own("revoke", id=request["id"]), {"ended": 1})
                else:
                    self.ended.add(SHELL.key)
                    self.broker.secrets.tick()
                self.refused("needs approval", "read", SHELL, name="example/token")

    def test_passwordless_access_blocks_requests_and_immediately_invalidates_pending_approval(self):
        self.add()
        self.root_path = "example belongs to the docker group"
        self.refused("docker group", "request", target="entry", name="example/token", reason="Why")
        self.root_path = None
        request = self.ask("request", target="entry", name="example/token", reason="Example work")
        self.root_path = "example can use sudo without a password"
        result = self.decide(request)
        self.assertEqual(result["state"], "failed")
        self.assertIn(self.root_path, result["execution"]["failure"])
        self.assertEqual(self.own("overview")["unprotected"], self.root_path)
        self.assertEqual(self.broker.secrets.grants, {})
        self.assertEqual(self.save()["access"], "now")

    def test_only_https_origins_can_approve(self):
        self.add()
        self.policy["origin"] = "http://vm.example:9080"
        self.refused("HTTPS", "request", target="entry", name="example/token", reason="Why")

    def test_optional_thread_allowlist_applies_before_open_access_and_writes(self):
        self.save()
        self.policy["secret_threads"] = ["thread-one"]
        validate_policy(self.policy)
        self.assertEqual(self.value("agent/example/token", ONE), b"agent-value")
        for holder in (TWO, SHELL):
            self.refused("disabled", "read", holder, name="agent/example/token")
            self.refused("disabled", "find", holder)
            self.refused("disabled", "save", holder, name="agent/example/token", replace=True)
        self.policy["secrets"] = "deny"
        self.refused("disabled", "read", ONE, name="agent/example/token")
        self.assertTrue(self.own("overview")["disabled"])

    def test_thread_allowlist_requires_full_distinct_ids_and_blocks_existing_grants(self):
        for invalid in ("thread-one", None, ["*"], ["t3:thread-one"], [42], ["é" * 8],
                        ["thread-one"] * 2, [f"thread-{index}" for index in range(65)]):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "secret_threads"):
                validate_policy({**self.policy, "secret_threads": invalid})
        self.add()
        self.grant("example/token")
        self.policy["secret_threads"] = []
        self.refused("disabled", "read", ONE, name="example/token")

    def test_policy_can_disable_the_store(self):
        self.policy["secrets"] = "deny"
        self.refused("disabled", "find")
        self.assertTrue(self.own("overview")["disabled"])


class AgentSecretTests(SecretCase):
    def test_saving_searching_and_reusing_needs_no_approval(self):
        saved = self.save(attributes={"project": "demo"})
        self.assertEqual((saved["level"], saved["creator"], saved["replaced"]), ("open", ONE.label, False))
        self.assertEqual(self.value("agent/example/token", TWO), b"agent-value")
        self.refused("already exists", "save", name="agent/example/token", kind="value", generate=True, description="Again")
        self.save(value="second", holder=TWO, replace=True)
        self.assertEqual(self.value("agent/example/token"), b"second")
        self.ask("restore", name="agent/example/token", previous=True)
        self.assertEqual(self.value("agent/example/token"), b"agent-value")

    def test_agents_stay_inside_their_prefix_and_cannot_lower_levels(self):
        self.add(level="open")
        self.refused("under agent/", "save", name="example/new", kind="value", generate=True, description="Example")
        self.refused("only open secrets under agent/", "edit", name="example/token", description="Mine")
        self.refused("owner decides", "archive", names=["example/token"], reason="Unused")
        self.save(level="guarded")
        self.refused("cannot|can raise", "edit", name="agent/example/token", level="open")
        self.refused("open or guarded", "edit", name="agent/example/token", level="private")
        self.refused("Unknown secret attributes", "edit", name="agent/example/token", attributes={"public_key": "forged"})
        with self.assertRaisesRegex(BrokerRequestRejected, "where agents save"):
            self.own("create", name="agent/example/other", kind="value", generate=True)

    def test_a_guarded_agent_secret_belongs_to_the_thread_that_saved_it(self):
        self.save(level="guarded")
        self.assertEqual(self.value("agent/example/token"), b"agent-value")
        self.refused("needs approval", "read", TWO, name="agent/example/token")
        self.refused("needs approval", "save", TWO, name="agent/example/token", kind="value", generate=True, replace=True,
                     description="Example")
        self.refused("owner decides", "archive", TWO, names=["agent/example/token"], reason="Unused")
        self.refused("their own thread", "edit", TWO, name="agent/example/token", description="Mine")
        # Changing it does not lock out its own thread.
        self.ask("edit", name="agent/example/token", description="Better", attributes={"url": "https://app.example"})
        self.assertEqual(self.value("agent/example/token"), b"agent-value")
        self.ask("edit", name="agent/example/token", attributes={"url": ""})
        self.assertEqual(self.ask("find", name="agent/example/token")["secrets"][0]["attributes"], {})

    def test_what_a_thread_saves_while_holding_a_group_joins_it(self):
        self.own("group", name="example-lab", level="guarded")
        self.own("group", name="example-web", level="guarded")
        for group in ("example-lab", "example-web"):
            self.add(f"{group}/token", group=group)
        self.refused("Request access to the group", "save", name="agent/lab", kind="value", generate=True, description="Example",
                     group="example-lab")
        self.grant("example-lab", target="group")
        saved = self.save("agent/lab")
        self.assertEqual((saved["group"], saved["level"]), ("example-lab", "guarded"))
        self.assertEqual(self.save("agent/apart", no_group=True)["group"], "")
        self.grant("example-web", target="group")
        self.refused("holds several groups", "save", name="agent/unclear", kind="value", generate=True, description="Example")
        self.assertEqual(self.save("agent/web", group="example-web")["group"], "example-web")

    def test_replacing_a_value_can_restate_its_group(self):
        self.own("group", name="example-lab", level="guarded")
        self.add("example-lab/token", group="example-lab")
        self.grant("example-lab", target="group")
        self.save("agent/apart", no_group=True)
        self.save("agent/lab", group="example-lab")

        apart = self.save("agent/apart", value="updated", replace=True, no_group=True)
        lab = self.save("agent/lab", value="updated", replace=True, group="example-lab")
        self.assertEqual((apart["group"], apart["replaced"]), ("", True))
        self.assertEqual((lab["group"], lab["replaced"]), ("example-lab", True))
        for name, grouping in (("agent/apart", {"group": "example-lab"}), ("agent/lab", {"no_group": True})):
            self.refused("Only the owner can move", "save", name=name, kind="value", description="Example",
                         generate=True, replace=True, **grouping)

    def test_archiving_proposals_go_to_the_owner(self):
        identifier = self.add()
        self.save()
        self.assertEqual(self.ask("archive", TWO, names=["agent/example/token"], reason="Unused")["archived"], ["agent/example/token"])
        self.assertEqual(self.ask("find")["total"], 1)
        self.assertEqual(self.ask("find", archived=True)["secrets"][0]["archived"]["reason"], "Unused")
        self.ask("restore", name="agent/example/token")
        request = self.ask("propose-archive", names=["example/token", "agent/example/token"], reason="Host removed")
        self.assertEqual(request["plan"]["effect"].split(".")[0], "Archive 2 secrets")
        self.assertEqual(self.decide(request)["state"], "succeeded")
        archived = self.store.entries[identifier]["archived"]
        self.assertEqual((archived["by"], archived["reason"]), (f"owner, proposed by {ONE.label}", "Host removed"))
        self.refused("only by the owner", "restore", name="example/token")

    def test_cleanup_says_what_this_thread_may_archive(self):
        self.add()
        self.save()
        self.elapsed += 91 * 86400
        rows = {row["name"]: row["can_archive"] for row in self.ask("cleanup")["candidates"]}
        self.assertEqual(rows, {"example/token": False, "agent/example/token": True})

    def test_writes_are_limited(self):
        with patch("common.service_tools.privilege_secrets.WRITES_PER_HOUR", 2):
            self.save("agent/one")
            self.save("agent/two")
            self.refused("Too many", "save", name="agent/three", kind="value", generate=True, description="Example")
            self.elapsed += 3601
            self.save("agent/three")


class RequestTests(SecretCase):
    def test_general_requests_cannot_name_another_thread(self):
        self.add()
        message = {"action": "request", "operation": "secret.grant", "reason": "Example", "parameters": {
            "target": "entry", "name": "example/token", "seconds": 60, "scope": "thread",
            "holder": {"key": TWO.key, "label": TWO.label}}}
        with self.assertRaisesRegex(BrokerRequestRejected, "basaltw agent secrets request"):
            self.broker.dispatch(message, 1000, holder=lambda: ONE)

    def test_calls_need_the_requester_and_a_known_process(self):
        message = {"action": "secrets", "call": "find", "arguments": {}}
        with self.assertRaises(PermissionError):
            self.broker.dispatch(message, 1001, holder=lambda: ONE)
        with self.assertRaisesRegex(PermissionError, "could not be identified"):
            self.broker.dispatch(message, 1000)
        # Only the approval identity and root have owner calls.
        for call in ("reveal", "overview"):
            self.refused("Unknown secret operation", call, id="x")
        with self.assertRaises(BrokerRequestRejected):
            self.broker.dispatch({**message, "call": "overview", "actor": "owner"}, 1000, holder=lambda: ONE)
        self.assertEqual(self.broker.dispatch({**message, "call": "overview", "actor": "controller"}, 0)["active"], 0)

    def test_malformed_arguments_are_rejected(self):
        self.add()
        for call, arguments in (("read", {}), ("read", {"name": ["example/token"]}), ("read", {"name": "example/token", "extra": 1}),
                                ("find", {"offset": -1}), ("find", {"query": 5}), ("archive", {"names": [], "reason": "x"}),
                                ("archive", {"names": [{}], "reason": "x"}), ("save", {"name": 5, "kind": "value", "description": "x"}),
                                ("save", {"name": "agent/x", "kind": [], "description": "x"}), ("release", {"id": []}),
                                ("request", {"target": "entry", "name": "example/token", "reason": "x", "seconds": "1h"}),
                                ("request", {"target": [], "name": "example/token", "reason": "x"}),
                                ("propose-archive", {"names": [5], "reason": "x"}), ("sign", {"name": "example/token"}),
                                ("certify", {"name": "example/token", "public_key": 5})):
            with self.subTest(call=call, arguments=arguments), self.assertRaises(BrokerRequestRejected):
                self.ask(call, **arguments)
        for call, arguments in (("create", {"name": "example/x", "kind": []}), ("group", {"name": [], "level": "open"}),
                                ("group", {"name": "example", "level": []}), ("revoke", {"id": []}), ("entry", {"id": []}),
                                ("update", {"id": "x", "revision": 1}), ("list", {"group": []})):
            with self.subTest(call=call, arguments=arguments):
                try:
                    self.own(call, **arguments)
                except BrokerRequestRejected:
                    pass

    def test_secret_requests_do_not_use_up_other_requests(self):
        self.add()
        for _ in range(8):
            self.ask("request", target="entry", name="example/token", reason="Example work")
        self.refused("quota", "request", target="entry", name="example/token", reason="Example work")
        self.assertEqual(self.broker.request(1000, "system.reboot", {}, "Example")["state"], "pending")

    def test_values_never_reach_requests_events_or_the_log(self):
        self.add()
        self.save(value="agent-value")
        self.grant("example/token")
        self.value("example/token")
        self.own("reveal", id=self.store.named("example/token")["id"])
        with closing(sqlite3.connect(os.path.join(self.directory, "state.db"))) as database:
            text = "\n".join(database.iterdump())
        with open(os.path.join(self.directory, "secrets/use.log"), encoding="utf-8") as stream:
            text += stream.read()
        for value in ("example-value", "agent-value"):
            self.assertNotIn(value, text)
            self.assertNotIn(encode(value), text)
        actions = [record["action"] for record in self.own("log")["records"]]
        self.assertEqual(actions, ["revealed", "read", "granted", "saved", "added"])

    def test_the_owners_list_can_be_grouped_and_narrowed(self):
        self.own("group", name="example-lab", level="guarded")
        self.save("agent/example/token")
        self.add("example/loose", level="open")
        self.add("example/member", group="example-lab")
        self.assertEqual(self.own("overview")["open"], 2)
        names = lambda **arguments: [row["name"] for row in self.own("list", **arguments)["secrets"]]
        self.assertEqual(names(grouped=True), ["example/member", "example/loose", "agent/example/token"])
        self.assertEqual(names(level="guarded"), ["example/member"])
        self.assertEqual(names(level="open", agent=True), ["agent/example/token"])
        self.assertEqual({row["name"] for row in self.own("log", name="example/loose")["records"]}, {"example/loose"})

    def test_old_settled_secret_requests_are_pruned(self):
        self.add()
        settled = self.grant("example/token")
        waiting = self.ask("request", target="entry", name="example/token", reason="Example work")
        other = self.broker.request(1000, "system.reboot", {}, "Example")
        self.broker.cancel(other["id"], 1000)
        with self.broker.db:
            self.broker.db.execute("UPDATE requests SET created=created-?", (SECRET_REQUEST_RETENTION_SECONDS + 1,))
        self.broker.prune_jobs()
        kept = {row["id"] for row in self.broker.db.execute("SELECT id FROM requests")}
        self.assertEqual(kept, {waiting["id"], other["id"]})
        self.assertFalse(self.broker.db.execute("SELECT 1 FROM events WHERE request_id=?", (settled["id"],)).fetchone())

    def test_lists_fit_one_message(self):
        for number in range(30):
            self.save(f"agent/example/{number:02}", attributes={"url": "https://app.example/" + "x" * 450})
        page = self.ask("find")
        self.assertEqual((page["total"], page["more"]), (30, True))
        rest = self.ask("find", offset=len(page["secrets"]))
        self.assertEqual(rest["secrets"][0]["name"], f"agent/example/{len(page['secrets']):02}")
        self.assertLessEqual(len(canonical(self.own("list"))), MAX_MESSAGE)


@unittest.skipUnless(shutil.which("ssh-keygen"), "ssh-keygen is not installed")
class KeyTests(SecretCase):
    def setUp(self):
        super().setUp()
        self.identifier = self.own("create", name="example/key", kind="ssh-key", generate=True,
                                   attributes={"username": "admin", "hosts": ["vm.example"]})["id"]

    def test_the_owners_key_is_used_but_never_read(self):
        entry = self.ask("find", name="example/key")["secrets"][0]
        self.assertTrue(entry["attributes"]["public_key"].startswith("ssh-ed25519 "))
        self.assertEqual(entry["uses"], ["sign"])
        self.refused("exec --ssh", "read", name="example/key")
        self.refused("needs approval", "sign", name="example/key")
        request = self.grant("example/key", seconds=3600)
        self.assertIn("use 1 key without seeing it", request["plan"]["effect"])
        self.refused("exec --ssh", "read", name="example/key")
        lease = self.ask("sign", name="example/key")
        self.assertEqual(self.ask("sign", name="example/key")["socket"], lease["socket"])
        self.assertEqual(len(self.leases.started), 1)
        _identifier, uid, process, seconds = self.leases.started[0]
        self.assertEqual((uid, process), (1000, ONE.process))
        self.assertAlmostEqual(seconds, 3600, delta=2)

    def test_a_lease_ends_with_its_grant_key_deadline_or_session(self):
        for end in ("release", "change", "expiry", "exit"):
            with self.subTest(end=end):
                self.leases.stopped.clear()
                self.grant("example/key", seconds=600)
                self.ask("sign", name="example/key", seconds=60)
                if end == "release":
                    self.ask("release")
                elif end == "change":
                    self.own("update", id=self.identifier, revision=self.store.entries[self.identifier]["revision"], generate=True)
                else:
                    if end == "expiry":
                        self.elapsed += 60
                    else:
                        self.ended.add(ONE.process)
                    self.broker.secrets.tick()
                self.assertEqual(self.leases.stopped, [self.leases.started[-1][0]])
                self.assertEqual(self.broker.secrets.leases, {})

    def test_a_broken_agent_is_reported_and_holds_no_slot(self):
        self.grant("example/key")
        self.leases.failing = True
        self.refused("could not be started", "sign", name="example/key")
        self.assertEqual(self.broker.secrets.leases, {})

    def test_an_agents_own_key_can_also_be_read(self):
        saved = self.ask("save", name="agent/key", kind="ssh-key", generate=True, description="Example")
        self.assertEqual(saved["uses"], ["sign", "read"])
        self.assertIn(b"OPENSSH PRIVATE KEY", self.value("agent/key"))
        self.refused("without a passphrase", "save", name="agent/bad", kind="ssh-key", secret={"private_key": encode("bad")},
                     description="Example")

    def test_restoring_a_key_restores_its_public_half(self):
        before = self.store.entries[self.identifier]["attributes"]["public_key"]
        self.own("update", id=self.identifier, revision=1, secret={"private_key": encode(generate_ssh_key())})
        self.assertNotEqual(self.store.entries[self.identifier]["attributes"]["public_key"], before)
        self.own("restore", id=self.identifier, previous=True)
        attributes = self.store.entries[self.identifier]["attributes"]
        self.assertEqual((attributes["public_key"], attributes["username"]), (before, "admin"))

    def test_certificates_stay_within_the_authoritys_accounts(self):
        self.own("create", name="example/ca", kind="ssh-ca", generate=True, attributes={"principals": ["admin", "deploy"]})
        public = self.store.entries[self.identifier]["attributes"]["public_key"]
        self.refused("needs approval", "certify", name="example/ca", public_key=public)
        self.grant("example/ca", seconds=1800)
        result = self.ask("certify", name="example/ca", public_key=public, principals=["deploy"])
        self.assertIn("-cert-v01@openssh.com", result["certificate"])
        self.assertAlmostEqual(result["expires"], self.clock() + 1800, delta=3)
        self.refused("only these accounts", "certify", name="example/ca", public_key=public, principals=["root"])
        self.refused("one OpenSSH public key", "certify", name="example/ca", public_key="ssh-ed25519")


class RootPathTests(SecretCase):
    @staticmethod
    def listing(rules="(ALL : ALL) ALL", defaults="env_reset, mail_badpass, use_pty"):
        return SimpleNamespace(returncode=0, stderr="", stdout=(
            f"Matching Defaults entries for example on vm:\n    {defaults}\n\n"
            f"User example may run the following commands on vm:\n    {rules}\n"))

    def check(self, groups, *, sudo=None, installed=True):
        names = dict(enumerate(groups, 100))
        with patch.object(privilege_escalation.pwd, "getpwuid", return_value=SimpleNamespace(pw_name="example", pw_gid=100)), \
                patch.object(privilege_escalation.os, "getgrouplist", return_value=[*names, 999]), \
                patch.object(privilege_escalation.grp, "getgrgid", side_effect=lambda gid: SimpleNamespace(gr_name=names[gid])), \
                patch.object(privilege_escalation.os.path, "exists", return_value=installed):
            return privilege_escalation.root_path(1000, Mock(side_effect=[sudo]))

    def test_groups_and_sudo_rules_are_reported(self):
        denied = SimpleNamespace(returncode=0, stdout="User example is not allowed to run sudo on vm.example.\n", stderr="")
        self.assertIsNone(self.check(["example", "users"], sudo=denied))
        self.assertIsNone(self.check(["example"], installed=False))
        self.assertIn("docker group", self.check(["example", "sudo", "docker"], sudo=self.listing()))
        self.assertIn("unknown", self.check(["example", "sudo"], installed=False))
        self.assertIn("root", privilege_escalation.root_path(0, Mock()))

    def test_password_required_sudo_still_needs_owner_approval(self):
        self.broker.secrets.escalation = lambda uid: self.check(["example", "sudo"], sudo=self.listing())
        self.add(level="strict")
        self.assertIsNone(self.own("overview")["unprotected"])
        self.refused("needs approval", "read", name="example/token")
        self.grant("example/token")
        self.assertEqual(self.value("example/token"), b"example-value")
        self.refused("was used", "read", name="example/token")

    def test_named_password_rules_are_allowed_for_secrets_but_still_rejected_by_restricted_setup(self):
        listing = self.listing("(root) PASSWD: /usr/bin/id\n    (root) /usr/bin/true")
        self.assertIsNone(self.check(["example"], sudo=listing))
        listing.stdout = listing.stdout.split("\n\n")[1]
        self.assertIsNone(self.check(["example"], sudo=listing))
        run = Mock(return_value=listing)
        self.assertTrue(privilege_escalation.has_sudo_grants("example", run))
        run.assert_called_once_with(["sudo", "-n", "-l", "-U", "example"], capture_output=True, check=False)

    def test_passwordless_exceptions_and_shared_authentication_block_grants(self):
        for listing in (self.listing("(ALL) NOPASSWD: ALL"),
                        self.listing("(ALL : ALL) ALL\n    (root) NOPASSWD: /usr/bin/id"),
                        self.listing("(root) /usr/bin/id, NOPASSWD: /usr/bin/true, PASSWD: /usr/bin/false"),
                        self.listing(defaults="env_reset, !authenticate"),
                        self.listing(defaults="env_reset\n\nRunas and Command-specific defaults for example:\n"
                                              "    Defaults!/usr/bin/true !authenticate"),
                        self.listing(defaults="exempt_group=sudo"),
                        self.listing(defaults="timestamp_type=global"),
                        self.listing(defaults="!tty_tickets")):
            with self.subTest(listing=listing):
                for groups in (["example"], ["example", "sudo"]):
                    self.assertIn("sudo", self.check(groups, sudo=listing))
        self.broker.secrets.escalation = lambda uid: self.check(["example", "sudo"], sudo=self.listing("(ALL) NOPASSWD: ALL"))
        self.add()
        self.refused("without a password", "request", target="entry", name="example/token", reason="Why")

    def test_an_unanswered_check_is_not_treated_as_safe(self):
        for sudo in (SimpleNamespace(returncode=1, stdout="", stderr="unable to open /etc/sudoers"), OSError("gone"),
                     SimpleNamespace(returncode=0, stdout="", stderr=""),
                     SimpleNamespace(returncode=0, stdout="User other may run the following commands on vm:\n    (ALL) ALL", stderr=""),
                     SimpleNamespace(returncode=0, stdout=self.listing().stdout, stderr="sudo: incomplete policy"),
                     SimpleNamespace(returncode=0, stdout="unknown policy\n\n" + self.listing().stdout, stderr=""),
                     self.listing(""), self.listing("(ALL) ALL\n    unrecognized entry"),
                     subprocess.TimeoutExpired("sudo", 10)):
            with self.subTest(sudo=sudo):
                self.assertIn("unknown", self.check(["example", "sudo"], sudo=sudo))


class LeaseRunnerTests(unittest.TestCase):
    def test_the_key_travels_only_in_a_removed_private_file(self):
        with tempfile.TemporaryDirectory() as directory:
            seen = {}

            def run(command, **_options):
                if command[0].endswith("systemd-run"):
                    path = next(item for item in command if "LoadCredential" in item).rsplit(":", 1)[1]
                    with open(path, encoding="utf-8") as stream:
                        seen.update(text=stream.read(), mode=os.stat(path).st_mode & 0o777, command=command)
                return subprocess.CompletedProcess(command, 0)

            runner = LeaseRunner(run=run, protect=lambda _path: None, runtime=directory)
            socket = runner.start("0011", b"example-key\r\n", 1000, "process:0:1:2", 60)
            self.assertEqual(socket, "/run/basaltwater-secret-lease-0011/agent.sock")
            self.assertEqual((seen["text"], seen["mode"]), ("example-key\n", 0o600))
            self.assertNotIn("example-key", " ".join(seen["command"]))
            self.assertEqual(os.listdir(directory), [])

    def test_failure_stops_the_unit_and_removes_the_file(self):
        with tempfile.TemporaryDirectory() as directory:
            commands = []

            def run(command, **_options):
                commands.append(command)
                if command[0].endswith("systemd-run"):
                    raise subprocess.TimeoutExpired(command, 30)
                return subprocess.CompletedProcess(command, 0)

            runner = LeaseRunner(run=run, protect=lambda _path: None, runtime=directory)
            with self.assertRaisesRegex(SecretError, "could not be started"):
                runner.start("0011", b"example-key", 1000, "process:0:1:2", 60)
            self.assertIn("basaltwater-secret-lease-0011.service", commands[-1])
            self.assertEqual(os.listdir(directory), [])


if __name__ == "__main__":
    unittest.main()

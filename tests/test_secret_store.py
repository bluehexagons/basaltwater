"""Tests for the brokered secret store's files, lifetimes, keys and process identity."""

from __future__ import annotations

import json
import os
import shutil
import stat
import tempfile
import unittest

from lib.process_holder import descends_from, identify, is_running, running_keys
from lib.secret_store import (
    HISTORY_SECONDS, MAX_SECRET_BYTES, PROCESS_GRACE_SECONDS, PURGE_SECONDS, SESSION_GRACE_SECONDS, STALE_SECONDS,
    SecretError, SecretStore, UseLog, decode, describe, encode, stricter, validate_attributes, validate_name, validate_secret,
)
from lib.secret_tools import generate_password, generate_ssh_key, public_key, sign_certificate, totp_code, totp_period

OWNER = {"key": "", "label": "owner"}
AGENT = {"key": "t3:thread-one", "label": "claude (T3 thread one)"}


class StoreCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = os.path.join(directory.name, "secrets")
        self.now = 1_800_000_000.0
        self.store = self.open()

    def open(self) -> SecretStore:
        return SecretStore(self.root, clock=lambda: self.now, protect=lambda *_args, **_options: None)

    def add(self, name="example/token", value="example-value", kind="value", creator=OWNER, **options) -> dict:
        field = {"login": "password", "value": "value"}[kind]
        return self.store.create(name, kind, {field: encode(value)}, creator, **options)


class StoreTests(StoreCase):
    def test_entries_and_groups_survive_reopening_in_private_files(self):
        self.store.save_group("example-lab", "Example lab", "strict")
        entry = self.add(group="example-lab", description="Example token", attributes={"url": "https://app.example"})
        self.assertEqual(entry["level"], "strict")
        self.assertEqual(stat.S_IMODE(os.stat(self.root).st_mode), 0o700)
        for name in os.listdir(self.root):
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.root, name)).st_mode), 0o600)
        reopened = self.open()
        self.assertEqual(reopened.entries, self.store.entries)
        self.assertEqual(reopened.groups, self.store.groups)

    def test_one_damaged_file_leaves_the_rest_usable(self):
        entry = self.add()
        with open(os.path.join(self.root, "f" * 32 + ".json"), "w", encoding="utf-8") as stream:
            stream.write("{broken")
        copied = {**entry, "id": "e" * 32}
        with open(os.path.join(self.root, "d" * 32 + ".json"), "w", encoding="utf-8") as stream:
            json.dump(copied, stream)
        reopened = self.open()
        self.assertEqual(list(reopened.entries), [entry["id"]])
        self.assertEqual(sorted(reopened.damaged), ["d" * 32 + ".json", "f" * 32 + ".json"])

    def test_names_fields_and_sizes_are_checked_without_repeating_values(self):
        for name in ("", "Example", "../example", "example/", "a/b/c/d/e/f/g", "example token", "example\n"):
            with self.subTest(name=name), self.assertRaises(SecretError):
                validate_name(name)
        for value in ({}, {"value": ""}, {"password": encode("example")}, {"value": "not base64!"},
                      {"value": encode("x" * (MAX_SECRET_BYTES + 1))}):
            with self.subTest(fields=list(value)), self.assertRaises(SecretError):
                validate_secret("value", value)
        with self.assertRaises(SecretError) as raised:
            validate_secret("login", {"password": encode(b"\xffexample")})
        self.assertNotIn("example", str(raised.exception))
        self.assertEqual(decode(validate_secret("value", {"value": encode(b"\0\xff")})["value"]), b"\0\xff")

    def test_attributes_reject_disguises_and_unsafe_principals(self):
        for value in ({"url": "https://app.example\u202e"}, {"username": "one\ntwo"}, {"other": "x"}, {"hosts": "one"},
                      {"principals": ["admin,root"]}, {"hosts": ["h"] * 33}):
            with self.subTest(value=value), self.assertRaises(SecretError):
                validate_attributes(value)
        self.assertEqual(validate_attributes({"url": " https://app.example ", "username": "", "hosts": ["a", "a"]}),
                         {"url": "https://app.example", "hosts": ["a"]})

    def test_replacing_a_value_keeps_the_earlier_one_for_a_while(self):
        entry = self.add(value="first")
        entry = self.store.update(entry["id"], secret={"value": encode("second")})
        self.assertEqual((entry["revision"], len(entry["history"])), (2, 1))
        entry = self.store.restore_previous(entry["id"])
        self.assertEqual(decode(entry["secret"]["value"]), b"first")
        # Restoring is itself undoable.
        self.assertEqual(decode(self.store.restore_previous(entry["id"])["secret"]["value"]), b"second")
        self.now += HISTORY_SECONDS
        self.store.maintain()
        self.assertEqual(self.store.entries[entry["id"]]["history"], [])
        with self.assertRaises(SecretError):
            self.store.restore_previous(entry["id"])

    def test_a_stale_form_cannot_overwrite_a_newer_change(self):
        entry = self.add()
        self.store.update(entry["id"], revision=1, description="Newer")
        with self.assertRaisesRegex(SecretError, "changed since"):
            self.store.update(entry["id"], revision=1, description="Older")

    def test_archive_restore_and_purge(self):
        entry = self.add()
        with self.assertRaisesRegex(SecretError, "Archive"):
            self.store.purge(entry["id"])
        self.store.archive(entry["id"], by="owner", reason="Unused")
        with self.assertRaises(SecretError):
            self.store.named("example/token")
        self.assertEqual(self.store.named("example/token", archived=True)["id"], entry["id"])
        replacement = self.add()
        with self.assertRaisesRegex(SecretError, "already exists"):
            self.store.restore(entry["id"])
        self.store.archive(replacement["id"], by="owner", reason="Unused")
        self.store.purge(replacement["id"])
        self.assertIsNone(self.store.restore(entry["id"])["archived"])
        self.assertEqual(os.listdir(self.root), [entry["id"] + ".json"])

    def test_lifetimes_archive_and_only_agent_entries_are_purged(self):
        dated = self.add("example/dated", lifetime=60)
        agent = self.add("agent/example/dated", creator=AGENT, lifetime=60)
        self.now += 60
        self.assertEqual({(action, entry["name"]) for action, entry in self.store.maintain()},
                         {("archived", "example/dated"), ("archived", "agent/example/dated")})
        self.now += PURGE_SECONDS
        self.assertEqual([(action, entry["id"]) for action, entry in self.store.maintain()], [("purged", agent["id"])])
        restored = self.store.restore(dated["id"])
        self.assertIsNone(restored["expires"])

    def test_session_entries_wait_for_their_thread_to_end(self):
        for key, grace in (("t3:thread-one", SESSION_GRACE_SECONDS), ("process:0:1:2", PROCESS_GRACE_SECONDS)):
            with self.subTest(key=key):
                entry = self.add(f"agent/{key[:2]}", creator=AGENT, session={"key": key, "seen": self.now})
                self.now += grace
                self.assertEqual(self.store.maintain(lambda key=key: {key}), [])
                self.now += grace - 1
                self.assertEqual(self.store.maintain(), [])
                # A broker restart cannot tell when the thread ended.
                self.store = self.open()
                self.now += grace - 1
                self.assertEqual(self.store.maintain(), [])
                self.now += 1
                self.assertEqual([item["id"] for _action, item in self.store.maintain()], [entry["id"]])

    def test_search_matches_every_word_and_prefers_the_project(self):
        self.add("example/database", description="Shared")
        self.add("agent/other/database", creator=AGENT, attributes={"project": "other"})
        self.add("agent/mine/database", creator=AGENT, attributes={"project": "mine", "hosts": ["db.example"]})
        self.assertEqual([entry["name"] for entry in self.store.search("DATABASE", project="mine")],
                         ["agent/mine/database", "agent/other/database", "example/database"])
        self.assertEqual([entry["name"] for entry in self.store.search("db.example database")], ["agent/mine/database"])
        self.assertEqual(self.store.search("example-value"), [])

    def test_cleanup_explains_each_candidate(self):
        attributes = {"url": "https://app.example", "username": "admin"}
        self.add("agent/old-login", "one", "login", AGENT, level="guarded", attributes=attributes)
        self.add("agent/copy", "same", creator=AGENT, level="open")
        self.add("agent/stale", "stale", creator=AGENT, level="open")
        self.now += STALE_SECONDS
        self.add("agent/new-login", "two", "login", AGENT, level="guarded", attributes=attributes)
        self.add("agent/original", "same", creator=AGENT, level="open")
        reasons = {entry["name"]: why for entry, why in self.store.cleanup_candidates(self.store.active())}
        self.assertEqual(set(reasons), {"agent/old-login", "agent/copy", "agent/stale"})
        self.assertIn("agent/new-login", reasons["agent/old-login"])
        self.assertIn("agent/original", reasons["agent/copy"])
        self.assertIn("90 days", reasons["agent/stale"])

    def test_cleanup_does_not_reveal_that_a_guarded_value_matches(self):
        self.add("example/guarded", "same", level="guarded")
        self.add("agent/copy", "same", creator=AGENT, level="open")
        self.assertEqual(self.store.cleanup_candidates(self.store.active()), [])
        self.assertEqual(list(self.store.copied_from_owner().values()), ["example/guarded"])

    def test_groups_need_to_exist_and_to_be_empty_before_deletion(self):
        with self.assertRaises(SecretError):
            self.add(group="missing")
        self.store.save_group("example-lab", "", "guarded")
        entry = self.add(group="example-lab")
        with self.assertRaisesRegex(SecretError, "before deleting"):
            self.store.delete_group("example-lab")
        self.store.archive(entry["id"], by="owner", reason="Done")
        self.store.delete_group("example-lab")
        self.assertEqual(self.store.restore(entry["id"])["group"], "")

    def test_descriptions_never_carry_values(self):
        entry = self.add(value="example-value")
        entry = self.store.update(entry["id"], secret={"value": encode("later-value"), "notes": encode("private note")})
        text = json.dumps(describe(entry))
        for value in ("example-value", "later-value", "private note"):
            self.assertNotIn(value, text)
            self.assertNotIn(encode(value), text)

    def test_levels_are_ordered(self):
        self.assertEqual(stricter("open", "guarded"), "guarded")
        self.assertEqual(stricter("private", "strict"), "private")


class UseLogTests(unittest.TestCase):
    def test_newest_first_with_paging_filter_and_rotation(self):
        with tempfile.TemporaryDirectory() as directory:
            log = UseLog(os.path.join(directory, "use.log"), max_bytes=2000, clock=lambda: 1.0)
            for number in range(40):
                log.add("read", f"example/{number}", "owner")
            self.assertLessEqual(os.path.getsize(log.path), 2000)
            self.assertTrue(os.path.exists(log.path + ".1"))
            self.assertEqual(stat.S_IMODE(os.stat(log.path).st_mode), 0o600)
            records, more = log.read(limit=3)
            self.assertEqual([record["name"] for record in records], ["example/39", "example/38", "example/37"])
            self.assertTrue(more)
            self.assertEqual(log.read(offset=3, limit=1)[0][0]["name"], "example/36")
            self.assertEqual(log.read(name="example/38", limit=5)[1], False)
            with open(log.path, "a", encoding="utf-8") as stream:
                stream.write("{torn")
            self.assertEqual(log.read(limit=1)[0][0]["name"], "example/39")


class ToolTests(unittest.TestCase):
    def test_one_time_codes_match_the_published_vectors(self):
        seed = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
        self.assertEqual(totp_code(seed, 59), "287082")
        self.assertEqual(totp_code(f"otpauth://totp/Example?secret={seed}&digits=8", 1111111109), "07081804")
        self.assertEqual(totp_period(seed), 30)
        self.assertEqual(totp_period(f"otpauth://totp/Example?secret={seed}&period=60"), 60)
        for value in ("not base32!", "otpauth://totp/Example", "", f"otpauth://totp/Example?secret={seed}&algorithm=MD5"):
            for read in (totp_code, totp_period):
                with self.subTest(value=value, read=read.__name__), self.assertRaises(SecretError):
                    read(value)

    def test_generated_passwords_need_no_quoting(self):
        self.assertRegex(generate_password(), r"\A[A-Za-z0-9]{32}\Z")
        self.assertNotEqual(generate_password(), generate_password())

    @unittest.skipUnless(shutil.which("ssh-keygen"), "ssh-keygen is not installed")
    def test_keys_are_generated_checked_and_certified(self):
        authority, key = generate_ssh_key(), generate_ssh_key()
        public = public_key(key.replace("\n", "\r\n"))
        self.assertTrue(public.startswith("ssh-ed25519 "))
        certificate = sign_certificate(authority, public, identity="example", principals=["admin"], seconds=300)
        self.assertTrue(certificate.startswith("ssh-ed25519-cert-v01@openssh.com "))
        for value in ("not a key", key.replace("OPENSSH", "OTHER")):
            with self.subTest(value=value[:9]), self.assertRaises(SecretError):
                public_key(value)
        with self.assertRaises(SecretError):
            sign_certificate(authority, public + "\nssh-ed25519 AAAA", identity="example", principals=["admin"], seconds=300)


class HolderTests(unittest.TestCase):
    """Build a small process table: name, parent, start, command line and environment."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.proc = directory.name
        os.makedirs(self.proc + "/sys/kernel/random")
        with open(self.proc + "/sys/kernel/random/boot_id", "w", encoding="ascii") as stream:
            stream.write("01234567-89ab-cdef-0123-456789abcdef\n")

    def process(self, pid, name, parent, *, start=100, command=(), environment=()):
        os.makedirs(f"{self.proc}/{pid}", exist_ok=True)
        for file, data in (("stat", f"{pid} ({name}) S {parent} " + "0 " * 17 + f"{start} 0 0\n"),
                           ("cmdline", "\0".join(command or (name,)) + "\0"), ("environ", "\0".join(environment) + "\0")):
            with open(f"{self.proc}/{pid}/{file}", "w", encoding="utf-8") as stream:
                stream.write(data)

    def test_a_t3_thread_keeps_its_identity_when_its_agent_restarts(self):
        self.process(10, "t3", 1)
        for pid, start in ((20, 200), (30, 300)):
            self.process(pid, "claude", 10, start=start, environment=("T3CODE_THREAD_ID=0123abcd-thread",))
            self.process(pid + 1, "a (odd) name", pid, start=start + 1)
        first, second = identify(21, proc=self.proc), identify(31, proc=self.proc)
        self.assertEqual(first.key, "t3:0123abcd-thread")
        self.assertEqual(first.key, second.key)
        self.assertNotEqual(first.process, second.process)
        self.assertEqual(first.label, "claude (T3 thread 0123abcd)")
        self.assertTrue(is_running(first.key, proc=self.proc))

    def test_other_sessions_use_their_outermost_agent_process(self):
        self.process(5, "tmux: server", 1)
        self.process(20, "bash", 5)
        self.process(21, "node", 20, start=150, command=("node", "/opt/bin/codex.js"))
        self.process(22, "claude", 21)
        self.process(23, "bash", 22)
        holder = identify(23, proc=self.proc)
        self.assertEqual((holder.key, holder.label), ("process:01234567:21:150", "codex (process 21)"))
        self.assertTrue(descends_from(23, holder.process, proc=self.proc))
        self.assertFalse(descends_from(20, holder.process, proc=self.proc))
        # A reused process number is a different session.
        self.process(21, "bash", 1, start=999)
        self.assertFalse(is_running(holder.key, proc=self.proc))

    def test_a_plain_shell_is_its_own_session(self):
        self.process(7, "sshd-session", 1)
        self.process(8, "bash", 7)
        self.process(9, "python3", 8)
        self.assertEqual(identify(9, proc=self.proc).label, "bash (process 8)")

    def test_running_keys_cover_only_the_account(self):
        self.process(20, "claude", 1, environment=("T3CODE_THREAD_ID=thread-0001",))
        self.process(30, "claude", 1, environment=("T3CODE_THREAD_ID=thread-0002",))
        owner = {"20": 1000, "30": 1001}
        keys = running_keys(1000, proc=self.proc, stat=lambda path: type("S", (), {"st_uid": owner[os.path.basename(path)]}))
        self.assertEqual(keys, {"process:01234567:20:100", "t3:thread-0001"})


if __name__ == "__main__":
    unittest.main()

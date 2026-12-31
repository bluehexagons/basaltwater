"""Decide who may use a stored secret, for the root broker.

Agents reach requester calls through the request socket, the owner reaches
owner calls through the approval identity or a root controller. A grant lives in
broker memory and covers exact entry revisions for one thread or the account.
Everything here runs under the broker's lock.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
import os
import secrets
import subprocess
import sys
import time

from lib.privilege_execution import ENVIRONMENT
from lib.privilege_policy import ID_PATTERN, MAX_MESSAGE, canonical, digest, protected_path
from lib.process_holder import Holder, is_running
from lib.secret_store import (
    AGENT_PREFIX, EXPIRY_NOTICE_SECONDS, KEY_KINDS, KINDS, LEVEL_LIMITS, SecretError, SecretStore, UseLog,
    describe, encode, decode, is_agent, line, longest_grant, stricter, validate_attributes, validate_group,
)
from lib.secret_tools import generate_password, generate_ssh_key, public_key, sign_certificate, totp_code

LEASE_HELPER = "/opt/basaltwater/common/service_tools/secret_lease.py"
LEASE_UNIT_PREFIX = "basaltwater-secret-lease-"
RUNTIME_DIR = "/run/basaltwater-privilege-broker"
OPERATIONS = frozenset({"secret.grant", "secret.archive"})
OWNER_REASON = "Archived by the owner"
DEFAULT_GRANT_SECONDS = 8 * 3600
MAX_REQUEST_ENTRIES = 40
MAX_LEASES = 8
MAX_CERTIFICATE_SECONDS = 86400
STRICT_READ_SECONDS = 600
CALLS_PER_MINUTE = 300
WRITES_PER_HOUR = 120
PAGE = 25
TEXT_FIELDS = ("action", "field", "group", "id", "kind", "level", "name", "query", "scope", "target")
MAINTAIN_SECONDS = 60
ESCALATION_CACHE_SECONDS = 60


def _requests_enabled(policy: dict, key: str) -> bool:
    if policy.get("secrets") == "deny":
        return False
    if "secret_threads" not in policy:
        return True
    return key.startswith("t3:") and key[3:] in policy["secret_threads"]


def uses(entry: dict) -> tuple[str, ...]:
    """What a requester may do with an entry it has access to."""
    if entry["kind"] not in KEY_KINDS:
        return ("read",)
    primary = "sign" if entry["kind"] == "ssh-key" else "certify"
    # The owner's private keys are never handed over; an agent wrote its own.
    return (primary, "read") if is_agent(entry) else (primary,)


def period(seconds: int) -> str:
    for size, name in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= size and seconds % size == 0:
            return f"{seconds // size} {name}{'s' if seconds != size else ''}"
    return f"{seconds} seconds"


def count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


@dataclass
class Grant:
    id: str
    key: str | None  # None lets any thread of the account use it.
    label: str
    target: str
    group: bool
    revisions: dict[str, int]
    created: float
    expires: float
    actor: str
    read: set[str] = field(default_factory=set)  # Fields already handed over from a strict entry.


@dataclass
class Lease:
    id: str
    grant: str | None
    entry: str
    revision: int
    process: str
    expires: float
    socket: str


class LeaseRunner:
    """Start and stop the unprivileged unit that holds one SSH key."""

    def __init__(self, *, run: Callable = subprocess.run, protect: Callable = protected_path, runtime: str = RUNTIME_DIR):
        self.run, self.protect, self.runtime = run, protect, runtime

    def _systemctl(self, *arguments: str) -> None:
        self.run(["/usr/bin/systemctl", "--no-ask-password", *arguments], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                 stderr=subprocess.DEVNULL, timeout=20, check=False, env=ENVIRONMENT)

    def start(self, identifier: str, key: bytes, uid: int, process: str, seconds: int) -> str:
        """Hand the key over as a systemd credential, never in arguments or the environment."""
        self.protect(LEASE_HELPER)
        unit, path = LEASE_UNIT_PREFIX + identifier, os.path.join(self.runtime, "lease-" + identifier)
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "wb") as stream:
            stream.write(key.replace(b"\r\n", b"\n").rstrip(b"\n") + b"\n")
        try:
            result = self.run([
                "/usr/bin/systemd-run", "--no-ask-password", "--quiet", "--collect", "--unit=" + unit,
                "--service-type=notify", f"--property=LoadCredential=key:{path}", "--property=DynamicUser=yes",
                "--property=RuntimeDirectory=" + unit, "--property=RuntimeDirectoryMode=0711",
                f"--property=RuntimeMaxSec={seconds + 30}", "--property=TimeoutStartSec=15", "--property=TimeoutStopSec=5",
                "--property=Restart=no", "--property=KillMode=control-group", "--property=NoNewPrivileges=yes",
                "--property=CapabilityBoundingSet=", "--property=ProtectSystem=strict", "--property=ProtectHome=yes",
                "--property=PrivateDevices=yes", "--property=PrivateNetwork=yes", "--property=RestrictAddressFamilies=AF_UNIX",
                "--property=ProtectKernelTunables=yes", "--property=ProtectControlGroups=yes", "--property=LockPersonality=yes",
                "--property=SystemCallFilter=@system-service", "--property=LimitCORE=0", "--property=MemoryMax=64M",
                "--property=TasksMax=24", "--property=UMask=0077", "--working-directory=/", "--",
                "/usr/bin/python3", "-I", LEASE_HELPER, "--uid", str(uid), "--process", process, "--seconds", str(seconds),
            ], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=False,
                env=ENVIRONMENT, cwd="/")
            if result.returncode:
                raise SecretError("The key could not be loaded into an agent. Check that it has no passphrase")
        except (OSError, subprocess.SubprocessError):
            self.stop(identifier)
            raise SecretError("The key agent could not be started") from None
        finally:
            os.unlink(path)
        return f"/run/{unit}/agent.sock"

    def stop(self, identifier: str) -> None:
        self._systemctl("stop", "--", LEASE_UNIT_PREFIX + identifier + ".service")

    def stop_all(self) -> None:
        """A restarted broker has no grants, so no earlier lease may outlive it."""
        self._systemctl("stop", "--", LEASE_UNIT_PREFIX + "*.service")
        try:
            names = os.listdir(self.runtime)
        except FileNotFoundError:
            return
        for name in names:
            if name.startswith("lease-"):
                os.unlink(os.path.join(self.runtime, name))


class SecretService:
    """Levels, grants, leases and the calls behind both sockets."""

    def __init__(self, store: SecretStore, log: UseLog, *, submit: Callable[..., dict], policy: Callable[[], dict],
                 escalation: Callable[[int], str | None], alive: Callable[[], set[str]] = set,
                 running: Callable[[str], bool] = is_running, leases: LeaseRunner | None = None,
                 clock: Callable[[], float] = time.time, runtime: str | None = RUNTIME_DIR):
        self.store, self.log, self.submit, self.policy = store, log, submit, policy
        self.escalation, self.alive, self.running, self.clock, self.runtime = escalation, alive, running, clock, runtime
        self.lease_runner = leases or LeaseRunner()
        self.grants: dict[str, Grant] = {}
        self.leases: dict[str, Lease] = {}
        self._calls: deque[float] = deque()
        self._writes: deque[float] = deque()
        self._escalation: tuple[float, int, str | None] | None = None
        self._next_maintenance = 0.0
        self.lease_runner.stop_all()

    # Shared checks

    def _spend(self, window: deque[float], limit: int, seconds: int) -> None:
        now = self.clock()
        while window and window[0] <= now - seconds:
            window.popleft()
        if len(window) >= limit:
            raise SecretError("Too many secret operations. Wait before trying again")
        window.append(now)

    @staticmethod
    def _fields(arguments: object, required: set[str], optional: set[str] = frozenset()) -> dict:
        if not isinstance(arguments, dict) or not required <= set(arguments) <= required | optional:
            raise SecretError("Invalid secret request fields")
        if any(key in arguments and not isinstance(arguments[key], str | None) for key in TEXT_FIELDS):
            raise SecretError("Invalid secret request fields")
        return arguments

    def _root_path(self, uid: int) -> str | None:
        now = self.clock()
        if self._escalation is None or self._escalation[1] != uid or not 0 <= now - self._escalation[0] < ESCALATION_CACHE_SECONDS:
            self._escalation = (now, uid, self.escalation(uid))
        return self._escalation[2]

    def _require_no_root_path(self, uid: int) -> None:
        if reason := self._root_path(uid):
            raise SecretError(f"Access cannot be granted because {reason}, so approval would protect nothing. "
                              "The owner can rerun agent VM setup with --web-panel --privilege-broker, --approval-panel or --harden-agent")

    def _covering(self, entry: dict, holder: Holder) -> Grant | None:
        now = self.clock()
        for grant in self.grants.values():
            if grant.expires > now and grant.key in (None, holder.key) and grant.revisions.get(entry["id"]) == entry["revision"]:
                return grant
        return None

    def access(self, entry: dict, holder: Holder) -> tuple[str, Grant | None]:
        """Return now, ask or no, with the grant that allows it."""
        if entry["archived"] or entry["level"] == "private":
            return "no", None
        if entry["level"] == "open" or entry["level"] == "guarded" and is_agent(entry) and entry["creator"].get("key") == holder.key:
            return "now", None
        grant = self._covering(entry, holder)
        return ("now" if grant else "ask"), grant

    def _visible(self, name: str, *, archived: bool = False) -> dict:
        entry = self.store.named(name, archived=archived)
        if entry["level"] == "private":
            raise SecretError(f"No {'archived ' if archived else ''}secret is named {entry['name']}")
        return entry

    def _usable(self, name: str, use: str, holder: Holder) -> tuple[dict, Grant | None]:
        entry = self._visible(name)
        if use not in uses(entry):
            raise SecretError(f"{name} is an owner's private key. Use it through an agent socket with exec --ssh"
                              if entry["kind"] == "ssh-key" and use == "read" else f"{name} does not support {use}")
        state, grant = self.access(entry, holder)
        if state != "now":
            raise SecretError(f"{name} needs approval. Request it with: basaltw agent secrets request {name} --reason WHY")
        return entry, grant

    def _used(self, entry: dict, action: str, holder: Holder, grant: Grant | None, **details) -> None:
        # Record before releasing anything, so a use can never go unlogged.
        self.log.add(action, entry["name"], holder.label, **({"grant": grant.id} if grant else {}), **details)
        self.store.touch(entry)

    def _changeable(self, entry: dict, holder: Holder) -> bool:
        return is_agent(entry) and (entry["level"] == "open" or entry["level"] == "guarded" and entry["creator"].get("key") == holder.key)

    def _row(self, entry: dict, holder: Holder | None = None) -> dict:
        row = {key: entry[key] for key in ("name", "kind", "group", "description", "attributes", "level", "limit", "changed", "used", "expires")}
        row.update(fields=list(entry["secret"]), creator=entry["creator"].get("label", ""))
        if entry["archived"]:
            row["archived"] = entry["archived"]
        if holder is not None:
            row.update(uses=list(uses(entry)), access=self.access(entry, holder)[0])
        return row

    @staticmethod
    def _fit(result: dict, key: str) -> dict:
        """Drop trailing rows until the reply fits one broker message."""
        while result[key] and len(canonical({"ok": True, "result": result}).encode()) > MAX_MESSAGE - 512:
            result[key].pop()
            result["more"] = True
        return result

    @staticmethod
    def _offset(value: object) -> int:
        if type(value) is not int or not 0 <= value <= 100_000:
            raise SecretError("Invalid page position")
        return value

    # Requests that need the owner

    def _review_rows(self, entries: list[dict]) -> list[dict]:
        rows = []
        for entry in entries:
            attributes = entry["attributes"]
            detail = " · ".join(filter(None, [attributes.get("username"), attributes.get("url") or ", ".join(attributes.get("hosts", [])[:3])]))
            rows.append({"id": entry["id"], "revision": entry["revision"], "name": entry["name"], "kind": entry["kind"],
                         "level": entry["level"], "uses": list(uses(entry)), "detail": detail[:120]})
        return rows

    def plan(self, policy: dict, uid: int, operation: str, parameters: dict) -> dict:
        """Record exactly which entry revisions a request covers."""
        if uid != policy["requester_uid"]:
            raise PermissionError("Account is not authorized to request privileges")
        if not _requests_enabled(policy, parameters["holder"]["key"]):
            raise PermissionError("Requests for stored secrets are disabled by administrator policy")
        if not policy["origin"].startswith("https://"):
            raise SecretError("The owner can only approve secrets over HTTPS. Set the panel up with HTTPS first")
        holder, omitted = parameters["holder"], 0
        if operation == "secret.archive":
            entries = [self._visible(name) for name in parameters["names"]]
            effect = f"Archive {count(len(entries), 'secret')}. Agents stop seeing them; you can restore them on the Secrets page."
        else:
            if parameters["target"] == "group":
                members = self.store.members(parameters["name"])
                entries = [entry for entry in members if entry["level"] == "guarded"]
                omitted = sum(entry["level"] == "strict" for entry in members)
                if parameters["name"] not in self.store.groups or not entries:
                    raise SecretError(f"The group {parameters['name']} has nothing that a grant would cover")
            else:
                entries = [self._visible(parameters["name"])]
                if entries[0]["level"] == "open":
                    raise SecretError(f"{parameters['name']} is open, so it needs no approval")
            limit = min(longest_grant(entry) for entry in entries)
            if parameters["seconds"] > limit:
                raise SecretError(f"Access to {parameters['name']} can last at most {period(limit)}")
            reads = sum("read" in uses(entry) for entry in entries)
            keys = len(entries) - reads
            who = "any agent of this account" if parameters["scope"] == "account" else holder["label"]
            if reads and entries[0]["level"] == "strict":
                effect = f"Within {period(parameters['seconds'])}, {who} can read this secret once."
            else:
                abilities = [f"read {count(reads, 'secret')}"] * bool(reads)
                abilities += [f"use {count(keys, 'key')} without seeing {'it' if keys == 1 else 'them'}"] * bool(keys)
                effect = f"For {period(parameters['seconds'])}, {who} can {' and '.join(abilities)}."
        if len(entries) > MAX_REQUEST_ENTRIES:
            raise SecretError(f"One request can cover at most {MAX_REQUEST_ENTRIES} secrets. Ask for fewer")
        plan = {"machine": policy["machine"], "uid": uid, "operation": operation, "parameters": parameters, "argv": [],
                "effect": effect, "policy_digest": digest(policy), "mode": "approve", "secrets": self._review_rows(entries)}
        if omitted:
            plan["omitted"] = omitted
        return plan

    def unchanged(self, plan: dict) -> bool:
        """Refuse an approval when anything it showed has changed since."""
        for row in plan["secrets"]:
            entry = self.store.entries.get(row["id"])
            if entry is None or entry["archived"] or entry["revision"] != row["revision"]:
                return False
        return True

    def apply(self, request: dict) -> None:
        """Carry out an approved request."""
        plan, parameters, now = request["plan"], request["plan"]["parameters"], self.clock()
        if plan["operation"] == "secret.archive":
            for row in plan["secrets"]:
                self._archive(self.store.get(row["id"]), f"{request['actor']}, proposed by {parameters['holder']['label']}", request["reason"])
            return
        self._require_no_root_path(plan["uid"])
        shared = parameters["scope"] == "account"
        self.grants[request["id"]] = Grant(
            request["id"], None if shared else parameters["holder"]["key"],
            "Any agent" if shared else parameters["holder"]["label"], parameters["name"], parameters["target"] == "group",
            {row["id"]: row["revision"] for row in plan["secrets"]}, now, now + parameters["seconds"], request["actor"])
        self.log.add("granted", parameters["name"], request["actor"], grant=request["id"], to=parameters["holder"]["label"],
                     seconds=parameters["seconds"], entries=len(plan["secrets"]))

    # Ending access

    def _stop_leases(self, matches: Callable[[Lease], bool]) -> None:
        for lease in [lease for lease in self.leases.values() if matches(lease)]:
            self.leases.pop(lease.id, None)
            try:
                self.lease_runner.stop(lease.id)
            except (OSError, subprocess.SubprocessError):
                # The unit also ends at its own deadline.
                print("A secret lease could not be stopped", file=sys.stderr)

    def _end(self, grant: Grant, actor: str, why: str) -> None:
        self.grants.pop(grant.id, None)
        self._stop_leases(lambda lease: lease.grant == grant.id)
        self.log.add("ended", grant.target, actor, grant=grant.id, why=why)

    def _changed(self, entry: dict) -> None:
        """Drop access that covered an earlier revision."""
        self._stop_leases(lambda lease: lease.entry == entry["id"] and lease.revision != entry["revision"])

    def tick(self) -> None:
        """End expired access every second and tidy the store every minute."""
        now = self.clock()
        for grant in list(self.grants.values()):
            if grant.expires <= now:
                self._end(grant, "broker", "expired")
            elif grant.key and not self.running(grant.key):
                self._end(grant, "broker", "its process exited")
        self._stop_leases(lambda lease: lease.expires <= now or not self.running(lease.process))
        if now >= self._next_maintenance:
            self._next_maintenance = now + MAINTAIN_SECONDS
            for action, entry in self.store.maintain(self.alive):
                self.log.add(action, entry["name"], "broker", why=(entry["archived"] or {}).get("reason", ""))
                self._changed(entry)

    # Requester calls

    def requester_call(self, uid: int, holder: Holder, call: object, arguments: object) -> dict:
        policy = self.policy()
        if uid != policy["requester_uid"]:
            raise PermissionError("Account is not authorized")
        if not _requests_enabled(policy, holder.key):
            raise SecretError("Requests for stored secrets are disabled by administrator policy")
        calls = {"find": self._find, "read": self._read, "save": self._save, "edit": self._edit, "request": self._request,
                 "grants": self._own_grants, "release": self._release, "archive": self._archive_own, "restore": self._restore_own,
                 "cleanup": self._cleanup, "propose-archive": self._propose_archive, "sign": self._sign, "certify": self._certify}
        if not isinstance(call, str) or call not in calls:
            raise SecretError("Unknown secret operation")
        self._spend(self._calls, CALLS_PER_MINUTE, 60)
        if call in {"save", "edit", "archive", "restore"}:
            self._spend(self._writes, WRITES_PER_HOUR, 3600)
        return calls[call](uid, holder, arguments)

    def _find(self, _uid: int, holder: Holder, arguments: object) -> dict:
        given = self._fields(arguments, set(), {"query", "project", "archived", "group", "offset", "name"})
        archived, offset = given.get("archived") is True, self._offset(given.get("offset", 0))
        if "name" in given:
            return {"secrets": [self._row(self._visible(given["name"], archived=archived), holder)], "more": False}
        entries = [entry for entry in self.store.search(given.get("query", ""), project=given.get("project", ""), archived=archived)
                   if entry["level"] != "private" and given.get("group") in (None, entry["group"])]
        shown = {entry["group"] for entry in entries if entry["group"]}
        page = entries[offset:offset + PAGE]
        return self._fit({"groups": {name: self.store.groups[name]["description"] for name in sorted(shown) if name in self.store.groups}
                          if not offset else {}, "secrets": [self._row(entry, holder) for entry in page], "total": len(entries),
                          "more": len(entries) > offset + PAGE}, "secrets")

    def _read(self, _uid: int, holder: Holder, arguments: object) -> dict:
        given = self._fields(arguments, {"name"}, {"field"})
        entry, grant = self._usable(given["name"], "read", holder)
        name = given.get("field") or KINDS[entry["kind"]][0]
        if name not in entry["secret"]:
            raise SecretError(f"{entry['name']} has no {name}. It has: " + ", ".join(entry["secret"]))
        # A one-time code is enough to sign in, and unlike its seed it stops working.
        value = encode(totp_code(decode(entry["secret"][name]).decode(), self.clock())) if name == "totp" else entry["secret"][name]
        if entry["level"] == "strict":
            if name in grant.read:
                raise SecretError(f"The approved read of {entry['name']} was used. Request it again")
            # The other fields of this secret stay readable, but only briefly.
            grant.read.add(name)
            grant.expires = min(grant.expires, self.clock() + STRICT_READ_SECONDS)
        self._used(entry, "read", holder, grant, field=name)
        return {"name": entry["name"], "field": name, "value": value, "attributes": entry["attributes"]}

    @staticmethod
    def _attributes(given: object, current: dict | None = None) -> dict:
        """Merge descriptive fields. A key's public half always follows its private one."""
        if not isinstance(given, dict) or "public_key" in given:
            raise SecretError("Unknown secret attributes")
        return validate_attributes({**(current or {}), **given})

    def _held_groups(self, holder: Holder) -> list[str]:
        now = self.clock()
        return sorted({grant.target for grant in self.grants.values()
                       if grant.group and grant.key == holder.key and grant.expires > now and grant.target in self.store.groups})

    def _agent_level(self, level: object, group: str) -> str:
        if level not in {None, "open", "guarded"}:
            raise SecretError("Agents can save secrets as open or guarded")
        floor = self.store.groups[group]["level"] if group else "open"
        return stricter(level or "open", floor)

    def _new_secret(self, kind: str, given: dict, attributes: dict) -> dict:
        """Take the supplied fields and, when asked, generate the main one."""
        secret, primary = given.get("secret", {}), KINDS[kind][0]
        if not isinstance(secret, dict) or given.get("generate") is True and primary in secret:
            raise SecretError("Supply a secret or ask for a generated one")
        if given.get("generate") is True:
            secret = {**secret, primary: encode(generate_ssh_key(self.runtime) if kind in KEY_KINDS else generate_password())}
        if kind in KEY_KINDS and secret.get(primary):
            attributes["public_key"] = public_key(decode(secret[primary]).decode("utf-8", "replace"))
        return secret

    def _session(self, given: dict, holder: Holder) -> dict | None:
        return {"key": holder.key, "seen": self.clock()} if given.get("session") is True else None

    def _save(self, _uid: int, holder: Holder, arguments: object) -> dict:
        given = self._fields(arguments, {"name", "kind", "description"},
                             {"secret", "generate", "attributes", "level", "lifetime", "session", "replace", "group", "no_group"})
        name, kind = given["name"], given["kind"]
        if not isinstance(name, str) or not name.startswith(AGENT_PREFIX):
            raise SecretError(f"Agents save secrets under {AGENT_PREFIX}, such as {AGENT_PREFIX}example/db-password")
        if kind not in KINDS or kind == "ssh-ca":
            raise SecretError("Agents can save the kinds: login, value and ssh-key")
        description = line(given["description"], "Description", 300, required=True)
        attributes = self._attributes(given.get("attributes") or {})
        existing = next((entry for entry in self.store.active() if entry["name"] == name), None)
        if existing is not None:
            return self._save_over(existing, holder, given, description)
        held = self._held_groups(holder)
        group = validate_group(given["group"]) if given.get("group") else ""
        if group and group not in held:
            raise SecretError(f"Request access to the group {group} before saving into it")
        if not group and held and given.get("no_group") is not True:
            if len(held) > 1:
                raise SecretError("This thread holds several groups. Name one with --group, or use --no-group: " + ", ".join(held))
            group = held[0]
        secret = self._new_secret(kind, given, attributes)
        entry = self.store.create(name, kind, secret, {"key": holder.key, "label": holder.label}, description=description,
                                  attributes=attributes, group=group, level=self._agent_level(given.get("level"), group),
                                  lifetime=given.get("lifetime"), session=self._session(given, holder))
        self.log.add("saved", name, holder.label, level=entry["level"])
        return {**self._row(entry, holder), "replaced": False}

    def _save_over(self, entry: dict, holder: Holder, given: dict, description: str) -> dict:
        if given.get("replace") is not True:
            raise SecretError(f"{entry['name']} already exists. Reuse it, or replace its value with --replace")
        if entry["level"] == "private" or self.access(entry, holder)[0] != "now":
            raise SecretError(f"{entry['name']} needs approval before this thread can replace it")
        if entry["kind"] != given["kind"]:
            raise SecretError(f"{entry['name']} is a {entry['kind']}. Save the new kind under another name")
        group = given.get("group")
        if (group and group != entry["group"]) or (given.get("no_group") and entry["group"]):
            raise SecretError("Only the owner can move a secret between groups")
        attributes = self._attributes(given.get("attributes") or {}, entry["attributes"])
        level = self._agent_level(given.get("level"), "")
        changes: dict = {"description": description, "level": stricter(entry["level"], level)}
        if given.get("lifetime") is not None:
            changes["lifetime"] = given["lifetime"]
        elif given.get("session") is True:
            changes["session"] = self._session(given, holder)
        secret = {**entry["secret"], **self._new_secret(entry["kind"], given, attributes)}
        entry = self.store.update(entry["id"], secret=secret, attributes=attributes, **changes)
        self._changed(entry)
        self.log.add("replaced", entry["name"], holder.label)
        return {**self._row(entry, holder), "replaced": True}

    def _edit(self, _uid: int, holder: Holder, arguments: object) -> dict:
        given = self._fields(arguments, {"name"}, {"description", "attributes", "level", "lifetime", "keep"})
        entry = self._visible(given["name"])
        if not self._changeable(entry, holder):
            raise SecretError(f"Agents can edit only open secrets under {AGENT_PREFIX} and ones their own thread saved")
        changes: dict = {}
        if "description" in given:
            changes["description"] = line(given["description"], "Description", 300, required=True)
        if "attributes" in given:
            changes["attributes"] = self._attributes(given["attributes"], entry["attributes"])
        if "level" in given:
            level = self._agent_level(given["level"], "")
            if stricter(level, entry["level"]) != level:
                raise SecretError("Agents can raise a secret's level but only the owner can lower it")
            changes["level"] = level
        if given.get("lifetime") is not None or given.get("keep") is True:
            changes["lifetime"] = given.get("lifetime")
        if not changes:
            raise SecretError("Nothing to change")
        entry = self.store.update(entry["id"], **changes)
        self._changed(entry)
        self.log.add("edited", entry["name"], holder.label, fields=sorted(changes))
        return self._row(entry, holder)

    def _request(self, uid: int, holder: Holder, arguments: object) -> dict:
        given = self._fields(arguments, {"target", "name", "reason"}, {"seconds", "scope", "review_seconds"})
        target, scope = given["target"], given.get("scope", "thread")
        if target not in {"entry", "group"} or scope not in {"thread", "account"}:
            raise SecretError("Request one secret or one group, for this thread or the whole account")
        self._require_no_root_path(uid)
        name = given["name"]
        entries = self.store.members(validate_group(name)) if target == "group" else [self._visible(name)]
        guarded = [entry for entry in entries if entry["level"] in LEVEL_LIMITS and (target == "entry" or entry["level"] == "guarded")]
        limit = min((longest_grant(entry) for entry in guarded), default=DEFAULT_GRANT_SECONDS)
        seconds = given.get("seconds")
        if seconds is None:
            seconds = min(DEFAULT_GRANT_SECONDS, limit)
        if type(seconds) is not int or seconds < 60:
            raise SecretError("Request access for at least one minute")
        reason = line(given["reason"], "Reason", 1000, required=True)
        parameters = {"target": target, "name": name, "seconds": seconds, "scope": scope,
                      "holder": {"key": holder.key, "label": holder.label}}
        return self.submit(uid, "secret.grant", parameters, reason, review_seconds=given.get("review_seconds"))

    def _grant_row(self, grant: Grant) -> dict:
        names = [self.store.entries[item]["name"] for item, revision in grant.revisions.items()
                 if item in self.store.entries and self.store.entries[item]["revision"] == revision]
        return {"id": grant.id, "target": grant.target, "group": grant.group, "holder": grant.label, "expires": int(grant.expires),
                "created": int(grant.created), "approved_by": grant.actor, "secrets": sorted(names)}

    def _own_grants(self, _uid: int, holder: Holder, arguments: object) -> dict:
        self._fields(arguments, set())
        rows = [self._grant_row(grant) for grant in self.grants.values()
                if grant.key in (None, holder.key) and grant.expires > self.clock()]
        return self._fit({"thread": holder.label, "grants": rows, "more": False}, "grants")

    def _release(self, _uid: int, holder: Holder, arguments: object) -> dict:
        given = self._fields(arguments, set(), {"id"})
        own = [grant for grant in self.grants.values() if grant.key == holder.key or given.get("id") == grant.id and grant.key is None]
        chosen = [grant for grant in own if given.get("id") in (None, grant.id)]
        if given.get("id") and not chosen:
            raise SecretError("This thread holds no grant with that ID")
        for grant in chosen:
            self._end(grant, holder.label, "released")
        return {"released": [grant.id for grant in chosen]}

    def _archive(self, entry: dict, actor: str, reason: str) -> None:
        entry = self.store.archive(entry["id"], by=actor[:200], reason=reason[:300])
        self._changed(entry)
        self.log.add("archived", entry["name"], actor, why=reason[:300])

    def _names(self, value: object) -> list[str]:
        if not isinstance(value, list) or not 1 <= len(value) <= MAX_REQUEST_ENTRIES or len(set(map(str, value))) != len(value):
            raise SecretError(f"Name between 1 and {MAX_REQUEST_ENTRIES} different secrets")
        return value

    def _archive_own(self, _uid: int, holder: Holder, arguments: object) -> dict:
        given = self._fields(arguments, {"names", "reason"})
        reason = line(given["reason"], "Reason", 300, required=True)
        entries = [self._visible(name) for name in self._names(given["names"])]
        if refused := [entry["name"] for entry in entries if not self._changeable(entry, holder)]:
            raise SecretError("The owner decides about these. Propose them with --propose: " + ", ".join(refused))
        for entry in entries:
            self._archive(entry, holder.label, reason)
        return {"archived": [entry["name"] for entry in entries]}

    def _propose_archive(self, uid: int, holder: Holder, arguments: object) -> dict:
        given = self._fields(arguments, {"names", "reason"}, {"review_seconds"})
        parameters = {"names": self._names(given["names"]), "holder": {"key": holder.key, "label": holder.label}}
        return self.submit(uid, "secret.archive", parameters, line(given["reason"], "Reason", 300, required=True),
                           review_seconds=given.get("review_seconds"))

    def _restore_value(self, entry: dict) -> dict:
        entry = self.store.restore_previous(entry["id"])
        if entry["kind"] in KEY_KINDS:
            public = public_key(decode(entry["secret"]["private_key"]).decode())
            entry = self.store.update(entry["id"], attributes={**entry["attributes"], "public_key": public})
        self._changed(entry)
        return entry

    def _restore_own(self, _uid: int, holder: Holder, arguments: object) -> dict:
        given = self._fields(arguments, {"name"}, {"previous"})
        previous = given.get("previous") is True
        entry = self._visible(given["name"], archived=not previous)
        if not self._changeable(entry, holder):
            raise SecretError(f"{entry['name']} can be restored only by the owner, on the Secrets page")
        entry = self._restore_value(entry) if previous else self.store.restore(entry["id"])
        self.log.add("restored", entry["name"], holder.label, **({"earlier_value": True} if previous else {}))
        return self._row(entry, holder)

    def _cleanup(self, _uid: int, holder: Holder, arguments: object) -> dict:
        self._fields(arguments, set())
        entries = [entry for entry in self.store.active() if entry["level"] != "private"]
        rows = [{"name": entry["name"], "why": why, "level": entry["level"], "description": entry["description"],
                 "can_archive": self._changeable(entry, holder)} for entry, why in self.store.cleanup_candidates(entries)]
        return self._fit({"candidates": rows, "more": False}, "candidates")

    # Using keys without revealing them

    def _deadline(self, grant: Grant | None, wanted: object, ceiling: int) -> int:
        remaining = int(grant.expires - self.clock()) if grant else ceiling
        if wanted is not None and (type(wanted) is not int or wanted < 60):
            raise SecretError("Ask for at least one minute")
        return max(1, min(remaining, ceiling, wanted or DEFAULT_GRANT_SECONDS))

    def _sign(self, uid: int, holder: Holder, arguments: object) -> dict:
        given = self._fields(arguments, {"name"}, {"seconds"})
        entry, grant = self._usable(given["name"], "sign", holder)
        now, grant_id = self.clock(), grant.id if grant else None
        lease = next((lease for lease in self.leases.values() if lease.entry == entry["id"] and lease.revision == entry["revision"]
                      and lease.process == holder.process and lease.grant == grant_id and lease.expires > now + 60), None)
        if lease is None:
            if len(self.leases) >= MAX_LEASES:
                raise SecretError("Too many keys are in use. Release one first")
            seconds = self._deadline(grant, given.get("seconds"), LEVEL_LIMITS["guarded"])
            identifier = secrets.token_hex(8)
            self._used(entry, "sign", holder, grant, seconds=seconds)
            path = self.lease_runner.start(identifier, decode(entry["secret"]["private_key"]), uid, holder.process, seconds)
            lease = Lease(identifier, grant_id, entry["id"], entry["revision"], holder.process, now + seconds, path)
            self.leases[identifier] = lease
        return {"name": entry["name"], "socket": lease.socket, "expires": int(lease.expires), "attributes": entry["attributes"]}

    def _certify(self, _uid: int, holder: Holder, arguments: object) -> dict:
        given = self._fields(arguments, {"name", "public_key"}, {"principals", "seconds"})
        entry, grant = self._usable(given["name"], "certify", holder)
        allowed = entry["attributes"].get("principals", [])
        principals = given.get("principals") or allowed
        if not principals or not isinstance(principals, list) or not set(map(str, principals)) <= set(allowed):
            raise SecretError(f"{entry['name']} can certify only these accounts: " + (", ".join(allowed) or "none are set"))
        seconds = self._deadline(grant, given.get("seconds"), MAX_CERTIFICATE_SECONDS)
        identity = f"{entry['name']} for {holder.label}"[:200]
        certificate = sign_certificate(decode(entry["secret"]["private_key"]).decode(), given["public_key"], identity=identity,
                                       principals=principals, seconds=seconds, directory=self.runtime)
        self._used(entry, "certify", holder, grant, seconds=seconds, principals=principals)
        return {"name": entry["name"], "certificate": certificate, "expires": int(self.clock()) + seconds, "principals": principals}

    # Owner calls, from the approval identity or a root controller

    def owner_call(self, actor: object, call: object, arguments: object) -> dict:
        actor = line(actor, "Actor", 128, required=True)
        calls = {"overview": self._overview, "list": self._list, "lookup": self._lookup, "entry": self._entry,
                 "reveal": self._reveal, "create": self._create, "update": self._update, "archive": self._owner_archive,
                 "restore": self._owner_restore, "purge": self._purge,
                 "group": self._group, "delete-group": self._delete_group, "revoke": self._revoke, "log": self._log}
        if not isinstance(call, str) or call not in calls:
            raise SecretError("Unknown secret operation")
        return calls[call](actor, arguments)

    def _overview(self, _actor: str, arguments: object) -> dict:
        self._fields(arguments, set())
        active, now = self.store.active(), self.clock()
        copied = self.store.copied_from_owner()
        policy = self.policy()
        rows = [self._grant_row(grant) for grant in sorted(self.grants.values(), key=lambda grant: grant.expires) if grant.expires > now]
        for row in rows:
            row["secrets"] = len(row["secrets"])
        return self._fit({
            "groups": {name: {**group, "count": sum(entry["group"] == name for entry in active)} for name, group in sorted(self.store.groups.items())},
            "active": len(active), "agent": sum(map(is_agent, active)), "archived": len(self.store.entries) - len(active),
            "open": sum(entry["level"] == "open" for entry in active),
            "expiring": sorted(entry["name"] for entry in active if entry["expires"] and entry["expires"] - now <= EXPIRY_NOTICE_SECONDS)[:20],
            "copied": {self.store.entries[key]["name"]: name for key, name in list(copied.items())[:20]},
            "damaged": self.store.damaged[:20], "unprotected": self._root_path(policy["requester_uid"]),
            "disabled": policy.get("secrets") == "deny", "grants": rows, "more": False}, "grants")

    def _list(self, _actor: str, arguments: object) -> dict:
        given = self._fields(arguments, set(), {"query", "group", "archived", "offset", "agent", "level", "grouped"})
        offset = self._offset(given.get("offset", 0))
        entries = [entry for entry in self.store.search(given.get("query") or "", archived=given.get("archived") is True)
                   if given.get("group") in (None, entry["group"]) and given.get("agent") in (None, is_agent(entry))
                   and given.get("level") in (None, entry["level"])]
        if given.get("grouped") is True:
            # Groups first, then what is in none, then what agents saved for themselves.
            entries.sort(key=lambda entry: (not entry["group"], entry["group"], is_agent(entry), entry["name"]))
        rows = [{"id": entry["id"], **self._row(entry)} for entry in entries[offset:offset + PAGE]]
        return self._fit({"secrets": rows, "total": len(entries), "offset": offset, "more": len(entries) > offset + PAGE}, "secrets")

    def _lookup(self, _actor: str, arguments: object) -> dict:
        """Find which names are taken, before an import."""
        names = set(self._names(self._fields(arguments, {"names"})["names"]))
        return {"found": {entry["name"]: {"id": entry["id"], "revision": entry["revision"], "kind": entry["kind"]}
                          for entry in self.store.active() if entry["name"] in names}}

    def _entry(self, _actor: str, arguments: object) -> dict:
        given = self._fields(arguments, {"id"})
        entry = self.store.get(given["id"])
        result = describe(entry)
        result["creator"] = entry["creator"].get("label", "")
        result["uses"] = list(uses(entry))
        result["copied"] = self.store.copied_from_owner().get(entry["id"])
        result["grants"] = [self._grant_row(grant) | {"secrets": []} for grant in self.grants.values()
                            if grant.revisions.get(entry["id"]) == entry["revision"] and grant.expires > self.clock()][:10]
        result["log"] = self.log.read(name=entry["name"], limit=12)[0]
        return self._fit(result, "log")

    def _reveal(self, actor: str, arguments: object) -> dict:
        given = self._fields(arguments, {"id"}, {"action"})
        action = given.get("action", "revealed")
        if action not in {"revealed", "exported"}:
            raise SecretError("Unknown secret operation")
        entry = self.store.get(given["id"])
        self.log.add(action, entry["name"], actor)
        return {"id": entry["id"], "name": entry["name"], "kind": entry["kind"], "secret": entry["secret"]}

    @staticmethod
    def _owner_name(name: object) -> str:
        if isinstance(name, str) and name.startswith(AGENT_PREFIX):
            raise SecretError(f"{AGENT_PREFIX} is where agents save theirs. Choose another name; set the level to open to let every agent use it")
        return name

    def _create(self, actor: str, arguments: object) -> dict:
        given = self._fields(arguments, {"name", "kind"}, {"secret", "generate", "description", "attributes", "group", "level",
                                                           "limit", "lifetime", "imported"})
        attributes = self._attributes(given.get("attributes") or {})
        if given["kind"] not in KINDS:
            raise SecretError("Kind must be one of: " + ", ".join(KINDS))
        secret = self._new_secret(given["kind"], given, attributes)
        # A backup also returns what agents had saved to where they look for it.
        name = given["name"] if given.get("imported") is True else self._owner_name(given["name"])
        entry = self.store.create(name, given["kind"], secret, {"key": "", "label": actor},
                                  description=given.get("description", ""), attributes=attributes, group=given.get("group", ""),
                                  level=given.get("level"), limit=given.get("limit"), lifetime=given.get("lifetime"))
        self.log.add("added", entry["name"], actor, level=entry["level"])
        return {"id": entry["id"], "name": entry["name"]}

    def _update(self, actor: str, arguments: object) -> dict:
        given = self._fields(arguments, {"id", "revision"}, {"name", "secret", "generate", "description", "attributes", "group", "level",
                                                             "limit", "lifetime"})
        entry = self.store.get(given["id"])
        changes = {key: given[key] for key in ("name", "description", "group", "level", "limit", "lifetime") if key in given}
        if changes.get("name", entry["name"]) != entry["name"]:
            self._owner_name(changes["name"])
        attributes = self._attributes(given.get("attributes") or {}, entry["attributes"])
        # Fields that a change does not mention stay. An empty one is removed.
        previous = entry["secret"]
        secret = {**previous, **self._new_secret(entry["kind"], given, attributes)}
        entry = self.store.update(entry["id"], revision=given["revision"], secret=secret, attributes=attributes, **changes)
        self._changed(entry)
        self.log.add("edited", entry["name"], actor, **({"value": True} if secret != previous else {}))
        return {"id": entry["id"], "name": entry["name"]}

    def _owner_archive(self, actor: str, arguments: object) -> dict:
        entry = self.store.get(self._fields(arguments, {"id"})["id"])
        self._archive(entry, actor, OWNER_REASON)
        return {"id": entry["id"]}

    def _owner_restore(self, actor: str, arguments: object) -> dict:
        given = self._fields(arguments, {"id"}, {"previous"})
        entry = self.store.get(given["id"])
        entry = self._restore_value(entry) if given.get("previous") is True else self.store.restore(entry["id"])
        self.log.add("restored", entry["name"], actor)
        return {"id": entry["id"]}

    def _purge(self, actor: str, arguments: object) -> dict:
        entry = self.store.purge(self.store.get(self._fields(arguments, {"id"})["id"])["id"])
        self.log.add("deleted", entry["name"], actor)
        return {"name": entry["name"]}

    def _group(self, actor: str, arguments: object) -> dict:
        given = self._fields(arguments, {"name", "level"}, {"description", "new"})
        if given.get("new") is True and given["name"] in self.store.groups:
            raise SecretError(f"A group named {given['name']} already exists")
        self.store.save_group(given["name"], given.get("description", ""), given["level"])
        self.log.add("group saved", given["name"], actor)
        return {"name": given["name"]}

    def _delete_group(self, actor: str, arguments: object) -> dict:
        name = validate_group(self._fields(arguments, {"name"})["name"])
        self.store.delete_group(name)
        self.log.add("group deleted", name, actor)
        return {"name": name}

    def _revoke(self, actor: str, arguments: object) -> dict:
        identifier = self._fields(arguments, {"id"})["id"]
        chosen = list(self.grants.values()) if identifier == "all" else [
            self.grants[identifier]] if isinstance(identifier, str) and ID_PATTERN.fullmatch(identifier) and identifier in self.grants else []
        for grant in chosen:
            self._end(grant, actor, "ended by the owner")
        return {"ended": len(chosen)}

    def _log(self, _actor: str, arguments: object) -> dict:
        given = self._fields(arguments, set(), {"offset", "name"})
        offset = self._offset(given.get("offset", 0))
        records, more = self.log.read(name=given.get("name") or None, offset=offset, limit=40)
        return self._fit({"records": records, "offset": offset, "more": more}, "records")

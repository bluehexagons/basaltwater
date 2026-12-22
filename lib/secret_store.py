"""Entries, groups and lifetimes for the broker's secret store.

Only the root broker opens this store. It decides nothing about who may use an
entry; common.service_tools.privilege_secrets does. Secret fields are base64 in
files and messages, so any byte value survives JSON.
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Callable, Iterable
import copy
import json
import os
import re
import secrets
import threading
import time
import unicodedata

from lib.atomic_io import ensure_directory_durable, read_json_file, remove_file_durable, write_json_atomic
from lib.privilege_policy import ID_PATTERN, canonical, protected_path

STORE_DIR = "/var/lib/basaltwater-privilege-broker/secrets"
AGENT_PREFIX = "agent/"
SCHEMA = 1

LEVELS = ("open", "guarded", "strict", "private")
LEVEL_SUMMARIES = {
    "open": "Any agent can use it without asking. Each use is logged.",
    "guarded": "An agent asks once, for this secret or its group.",
    "strict": "An agent asks every time, and a group grant never covers it.",
    "private": "Agents cannot use or see it.",
}
LEVEL_LIMITS = {"guarded": 7 * 86400, "strict": 3600}
# Secret fields of each kind; the first is required and is the default to read.
KINDS = {
    "login": ("password", "totp", "notes"),
    "value": ("value", "notes"),
    "ssh-key": ("private_key", "notes"),
    "ssh-ca": ("private_key", "notes"),
}
KIND_LABELS = {"login": "Login", "value": "Value or token", "ssh-key": "SSH key", "ssh-ca": "SSH certificate authority"}
KEY_KINDS = frozenset({"ssh-key", "ssh-ca"})

MAX_SECRET_BYTES = 8 * 1024
MAX_ATTRIBUTE_BYTES = 3 * 1024
MAX_DESCRIPTION = 300
MAX_ENTRIES = 2000
MAX_AGENT_ENTRIES = 500
MAX_GROUPS = 100
MAX_ENTRY_FILE_BYTES = 128 * 1024
HISTORY_LIMIT = 5
HISTORY_SECONDS = 30 * 86400
PURGE_SECONDS = 90 * 86400
STALE_SECONDS = 90 * 86400
EXPIRY_NOTICE_SECONDS = 7 * 86400
MAX_LIFETIME_SECONDS = 10 * 365 * 86400
USED_RESOLUTION_SECONDS = 3600
SESSION_GRACE_SECONDS = 12 * 3600
PROCESS_GRACE_SECONDS = 300

_NAME_PART = r"[a-z0-9][a-z0-9._-]{0,62}"
NAME_PATTERN = re.compile(rf"{_NAME_PART}(?:/{_NAME_PART}){{0,5}}\Z")
GROUP_PATTERN = re.compile(r"[a-z0-9][a-z0-9-]{0,62}\Z")
_INVISIBLE = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})


class SecretError(ValueError):
    """A rejection whose message names no secret value and is safe to show."""


def line(value: object, label: str, limit: int, *, required: bool = False) -> str:
    """Accept one displayable line; invisible characters could disguise a review."""
    if not isinstance(value, str) or len(value) > limit:
        raise SecretError(f"{label} must be text of at most {limit} characters")
    value = value.strip()
    if any(unicodedata.category(character) in _INVISIBLE for character in value):
        raise SecretError(f"{label} must be a single line without control characters")
    if required and not value:
        raise SecretError(f"{label} is required")
    return value


def validate_name(name: object) -> str:
    if not isinstance(name, str) or not NAME_PATTERN.fullmatch(name):
        raise SecretError("Use a name such as example/registry-token: lowercase letters, digits, dots, dashes, "
                          "underscores and up to five slashes")
    return name


def validate_group(name: object) -> str:
    if not isinstance(name, str) or not GROUP_PATTERN.fullmatch(name):
        raise SecretError("Use a group name such as example-lab: lowercase letters, digits and dashes")
    return name


def validate_level(level: object) -> str:
    if level not in LEVELS:
        raise SecretError("Level must be one of: " + ", ".join(LEVELS))
    return level


def validate_attributes(value: object) -> dict:
    """Normalize the descriptive fields that agents can search and read."""
    if not isinstance(value, dict) or set(value) - {"url", "username", "hosts", "principals", "project", "public_key"}:
        raise SecretError("Unknown secret attributes")
    result: dict = {}
    for key, limit in (("url", 500), ("username", 200), ("project", 100), ("public_key", 2500)):
        if text := line(value.get(key) or "", key.replace("_", " ").capitalize(), limit):
            result[key] = text
    for key in ("hosts", "principals"):
        items = value.get(key) or []
        if not isinstance(items, list) or len(items) > 32:
            raise SecretError(f"{key.capitalize()} must be a list of at most 32 names")
        if cleaned := list(dict.fromkeys(line(item, key.capitalize(), 255, required=True) for item in items)):
            result[key] = cleaned
    if any(not re.fullmatch(r"[A-Za-z0-9_.@-]{1,64}", item) for item in result.get("principals", [])):
        raise SecretError("Principals may contain letters, digits, dots, dashes, underscores and @")
    if len(canonical(result).encode()) > MAX_ATTRIBUTE_BYTES:
        raise SecretError("The descriptive fields are too long together")
    return result


def encode(value: str | bytes) -> str:
    return base64.b64encode(value.encode() if isinstance(value, str) else value).decode()


def decode(value: object) -> bytes:
    try:
        return base64.b64decode(value, validate=True)
    except (TypeError, ValueError, binascii.Error):
        raise SecretError("A secret field is not valid base64") from None


def validate_secret(kind: str, value: object) -> dict[str, str]:
    """Check encoded secret fields. Errors never repeat their content."""
    fields = KINDS[kind]
    if not isinstance(value, dict) or set(value) - set(fields):
        raise SecretError("Unknown secret fields for this kind")
    result, total = {}, 0
    for field in fields:
        raw = decode(value[field]) if value.get(field) else b""
        if not raw:
            continue
        total += len(raw)
        if field != "value":
            try:
                raw.decode("utf-8")
            except UnicodeDecodeError:
                raise SecretError(f"The {field.replace('_', ' ')} must be UTF-8 text") from None
        result[field] = encode(raw)
    if fields[0] not in result:
        raise SecretError(f"The {fields[0].replace('_', ' ')} is empty")
    if total > MAX_SECRET_BYTES:
        raise SecretError(f"A secret can hold at most {MAX_SECRET_BYTES // 1024} KiB")
    return result


def stricter(first: str, second: str) -> str:
    return max(first, second, key=LEVELS.index)


def is_agent(entry: dict) -> bool:
    return entry["name"].startswith(AGENT_PREFIX)


def longest_grant(entry: dict) -> int:
    limit = LEVEL_LIMITS.get(entry["level"], LEVEL_LIMITS["guarded"])
    return min(limit, entry["limit"]) if entry["limit"] else limit


def describe(entry: dict) -> dict:
    """Everything about an entry except its secret fields and earlier versions."""
    result = {key: copy.deepcopy(value) for key, value in entry.items() if key not in {"secret", "history", "schema"}}
    result["fields"] = list(entry["secret"])
    result["previous"] = [{"replaced": item["replaced"], "revision": item["revision"]} for item in entry["history"]]
    return result


def _validate_entry(value: object) -> dict:
    """Check a stored entry's shape, so one damaged file cannot stop the broker."""
    keys = {"schema", "id", "name", "group", "kind", "description", "attributes", "level", "limit", "created", "changed",
            "used", "expires", "session", "revision", "creator", "secret", "history", "archived"}
    if (not isinstance(value, dict) or set(value) != keys or value["schema"] != SCHEMA
            or not ID_PATTERN.fullmatch(value["id"]) or value["kind"] not in KINDS or value["level"] not in LEVELS
            or type(value["revision"]) is not int or not isinstance(value["creator"], dict)
            or not isinstance(value["history"], list)):
        raise SecretError("Damaged secret entry")
    validate_name(value["name"])
    if value["group"]:
        validate_group(value["group"])
    value["attributes"] = validate_attributes(value["attributes"])
    value["secret"] = validate_secret(value["kind"], value["secret"])
    return value


class SecretStore:
    """Hold every entry in memory and write each change to its own file first."""

    def __init__(self, root: str = STORE_DIR, *, clock: Callable[[], float] = time.time,
                 protect: Callable[..., None] = protected_path):
        self.root, self.clock, self.protect = root, clock, protect
        self.lock = threading.RLock()
        self.entries: dict[str, dict] = {}
        self.groups: dict[str, dict] = {}
        self.damaged: list[str] = []
        self._load()

    def _path(self, identifier: str) -> str:
        return os.path.join(self.root, identifier + ".json")

    def _load(self) -> None:
        ensure_directory_durable(self.root)
        os.chmod(self.root, 0o700)
        self.protect(self.root, directory=True)
        for name in sorted(os.listdir(self.root)):
            identifier, extension = os.path.splitext(name)
            if extension != ".json" or identifier != "groups" and not ID_PATTERN.fullmatch(identifier):
                continue
            try:
                value = read_json_file(os.path.join(self.root, name), max_bytes=MAX_ENTRY_FILE_BYTES)
                if identifier == "groups":
                    if not isinstance(value, dict):
                        raise SecretError("Damaged group list")
                    self.groups = {validate_group(key): {"description": line(item["description"], "Description", MAX_DESCRIPTION),
                                                         "level": validate_level(item["level"])} for key, item in value.items()}
                    continue
                entry = _validate_entry(value)
                if entry["id"] != identifier:
                    raise SecretError("Damaged secret entry")
                self.entries[identifier] = entry
            except (OSError, ValueError, KeyError, TypeError):
                self.damaged.append(name)
        # The process that saved a session entry could not be observed while the
        # broker was stopped, so give it a full grace period again.
        for entry in self.entries.values():
            if entry["session"]:
                entry["session"]["seen"] = self.clock()

    def _write(self, entry: dict) -> dict:
        write_json_atomic(self._path(entry["id"]), entry, indent=None, max_bytes=MAX_ENTRY_FILE_BYTES)
        self.entries[entry["id"]] = entry
        return entry

    def _write_groups(self, groups: dict[str, dict]) -> None:
        write_json_atomic(os.path.join(self.root, "groups.json"), groups, sort_keys=True, max_bytes=MAX_ENTRY_FILE_BYTES)
        self.groups = groups

    # Lookup

    def active(self) -> list[dict]:
        return [entry for entry in self.entries.values() if entry["archived"] is None]

    def named(self, name: str, *, archived: bool = False) -> dict:
        """Find the active entry with a name, or its most recently archived one."""
        validate_name(name)
        matches = [entry for entry in self.entries.values() if entry["name"] == name and bool(entry["archived"]) == archived]
        if not matches:
            raise SecretError(f"No {'archived ' if archived else ''}secret is named {name}")
        return max(matches, key=lambda entry: entry["archived"]["at"] if archived else 0)

    def get(self, identifier: object) -> dict:
        entry = self.entries.get(identifier) if isinstance(identifier, str) else None
        if entry is None:
            raise SecretError("That secret no longer exists")
        return entry

    def members(self, group: str) -> list[dict]:
        return sorted((entry for entry in self.active() if entry["group"] == group), key=lambda entry: entry["name"])

    def search(self, query: str, *, project: str = "", archived: bool = False) -> list[dict]:
        """Match every word against names and descriptive fields, never values."""
        words = line(query, "Search", 200).casefold().split()
        ranked = []
        for entry in self.entries.values():
            if bool(entry["archived"]) != archived:
                continue
            attributes = entry["attributes"]
            name = entry["name"].casefold()
            other = " ".join([entry["group"], entry["kind"], entry["description"], attributes.get("url", ""),
                              attributes.get("username", ""), attributes.get("project", ""),
                              *attributes.get("hosts", [])]).casefold()
            if all(word in name or word in other for word in words):
                same_project = bool(project) and attributes.get("project") == project
                ranked.append((not same_project, -sum(word in name for word in words), name, entry))
        return [item[-1] for item in sorted(ranked, key=lambda item: item[:3])]

    # Changes

    def _check_free(self, name: str) -> None:
        if any(entry["name"] == name for entry in self.active()):
            raise SecretError(f"A secret named {name} already exists")

    def _check_group(self, group: str) -> str:
        if group and validate_group(group) not in self.groups:
            raise SecretError(f"There is no group named {group}")
        return group

    def _expiry(self, seconds: object) -> int | None:
        if seconds is None:
            return None
        if type(seconds) is not int or not 60 <= seconds <= MAX_LIFETIME_SECONDS:
            raise SecretError("A secret's lifetime must be between one minute and ten years")
        return int(self.clock()) + seconds

    @staticmethod
    def _limit(value: object, level: str) -> int | None:
        if value is None:
            return None
        if type(value) is not int or not 60 <= value <= LEVEL_LIMITS["guarded"]:
            raise SecretError("The longest grant must be between one minute and seven days")
        return value

    def create(self, name: str, kind: str, secret: dict, creator: dict, *, description: str = "",
               attributes: dict | None = None, group: str = "", level: str | None = None, limit: int | None = None,
               lifetime: int | None = None, session: dict | None = None) -> dict:
        with self.lock:
            validate_name(name)
            if kind not in KINDS:
                raise SecretError("Kind must be one of: " + ", ".join(KINDS))
            self._check_free(name)
            self._check_group(group)
            agents = sum(is_agent(entry) for entry in self.entries.values())
            if len(self.entries) >= MAX_ENTRIES or name.startswith(AGENT_PREFIX) and agents >= MAX_AGENT_ENTRIES:
                raise SecretError("The store is full. Delete archived secrets on the Secrets page first")
            level = validate_level(level or (self.groups[group]["level"] if group else "guarded"))
            now = int(self.clock())
            return self._write({
                "schema": SCHEMA, "id": secrets.token_hex(16), "name": name, "group": group, "kind": kind,
                "description": line(description, "Description", MAX_DESCRIPTION),
                "attributes": validate_attributes(attributes or {}), "level": level, "limit": self._limit(limit, level),
                "created": now, "changed": now, "used": None, "expires": self._expiry(lifetime), "session": session,
                "revision": 1, "creator": creator, "secret": validate_secret(kind, secret), "history": [], "archived": None})

    def update(self, identifier: str, *, revision: int | None = None, secret: dict | None = None, **changes) -> dict:
        """Change named fields. A replaced secret stays restorable for a while."""
        with self.lock:
            entry = copy.deepcopy(self.get(identifier))
            if revision is not None and revision != entry["revision"]:
                raise SecretError("This secret changed since you opened it. Reload the page and try again")
            if entry["archived"]:
                raise SecretError("Restore this secret before changing it")
            if "name" in changes and validate_name(changes["name"]) != entry["name"]:
                self._check_free(changes["name"])
                entry["name"] = changes["name"]
            if "group" in changes:
                entry["group"] = self._check_group(changes["group"])
            if "level" in changes:
                entry["level"] = validate_level(changes["level"])
            if "limit" in changes:
                entry["limit"] = self._limit(changes["limit"], entry["level"])
            if "description" in changes:
                entry["description"] = line(changes["description"], "Description", MAX_DESCRIPTION)
            if "attributes" in changes:
                entry["attributes"] = validate_attributes(changes["attributes"])
            if "lifetime" in changes:
                entry["expires"], entry["session"] = self._expiry(changes["lifetime"]), None
            if "session" in changes:
                entry["session"] = changes["session"]
            if secret is not None:
                self._replace_secret(entry, validate_secret(entry["kind"], secret))
            entry["changed"], entry["revision"] = int(self.clock()), entry["revision"] + 1
            return self._write(entry)

    def _replace_secret(self, entry: dict, secret: dict) -> None:
        if secret != entry["secret"]:
            entry["history"] = [{"replaced": int(self.clock()), "revision": entry["revision"], "secret": entry["secret"]},
                                *entry["history"]][:HISTORY_LIMIT]
            entry["secret"] = secret

    def restore_previous(self, identifier: str) -> dict:
        """Swap back the value that the latest replacement removed."""
        with self.lock:
            entry = copy.deepcopy(self.get(identifier))
            if entry["archived"]:
                raise SecretError("Restore this secret before changing it")
            if not entry["history"]:
                raise SecretError("This secret has no earlier value")
            previous = entry["history"].pop(0)
            self._replace_secret(entry, previous["secret"])
            entry["changed"], entry["revision"] = int(self.clock()), entry["revision"] + 1
            return self._write(entry)

    def archive(self, identifier: str, *, by: str, reason: str) -> dict:
        with self.lock:
            entry = copy.deepcopy(self.get(identifier))
            if entry["archived"]:
                return entry
            entry["archived"] = {"at": int(self.clock()), "by": line(by, "Actor", 200),
                                 "reason": line(reason, "Reason", MAX_DESCRIPTION)}
            entry["revision"] += 1
            return self._write(entry)

    def restore(self, identifier: str) -> dict:
        """Return an archived entry to use; an elapsed lifetime does not come back."""
        with self.lock:
            entry = copy.deepcopy(self.get(identifier))
            if entry["archived"] is None:
                return entry
            self._check_free(entry["name"])
            now = int(self.clock())
            if entry["expires"] is not None and entry["expires"] <= now:
                entry["expires"] = None
            if entry["group"] not in self.groups:
                entry["group"] = ""
            # Restarting the clock keeps cleanup from proposing it again at once.
            entry.update(archived=None, session=None, changed=now, revision=entry["revision"] + 1)
            return self._write(entry)

    def purge(self, identifier: str) -> dict:
        with self.lock:
            entry = self.get(identifier)
            if entry["archived"] is None:
                raise SecretError("Archive this secret before deleting it")
            remove_file_durable(self._path(identifier))
            return self.entries.pop(identifier)

    def touch(self, entry: dict) -> None:
        """Record a use, coarsely, without counting as a change."""
        with self.lock:
            now = int(self.clock())
            if entry["used"] is None or now - entry["used"] >= USED_RESOLUTION_SECONDS:
                self._write({**entry, "used": now})

    def save_group(self, name: str, description: str, level: str) -> None:
        with self.lock:
            validate_group(name)
            if name not in self.groups and len(self.groups) >= MAX_GROUPS:
                raise SecretError(f"At most {MAX_GROUPS} groups can exist")
            self._write_groups({**self.groups, name: {"description": line(description, "Description", MAX_DESCRIPTION),
                                                      "level": validate_level(level)}})

    def delete_group(self, name: str) -> None:
        with self.lock:
            if self.members(name):
                raise SecretError("Move or archive the group's secrets before deleting it")
            self._write_groups({key: value for key, value in self.groups.items() if key != name})

    # Lifetimes and cleanup

    def maintain(self, alive: Callable[[], set[str]] = set) -> list[tuple[str, dict]]:
        """Archive ended entries and purge old agent ones. Return what changed."""
        with self.lock:
            now, changes = self.clock(), []
            sessions = [entry for entry in self.active() if entry["session"]]
            running = alive() if sessions else set()
            for entry in sessions:
                if entry["session"]["key"] in running:
                    entry["session"]["seen"] = now
            for entry in list(self.entries.values()):
                if entry["archived"]:
                    if is_agent(entry) and now - entry["archived"]["at"] >= PURGE_SECONDS:
                        changes.append(("purged", self.purge(entry["id"])))
                    continue
                session = entry["session"]
                grace = SESSION_GRACE_SECONDS if session and session["key"].startswith("t3:") else PROCESS_GRACE_SECONDS
                if entry["expires"] is not None and entry["expires"] <= now:
                    changes.append(("archived", self.archive(entry["id"], by="broker", reason="Its lifetime ended")))
                elif session and now - session["seen"] >= grace:
                    changes.append(("archived", self.archive(entry["id"], by="broker", reason="The thread that saved it ended")))
                elif entry["history"] and now - entry["history"][-1]["replaced"] >= HISTORY_SECONDS:
                    kept = [item for item in entry["history"] if now - item["replaced"] < HISTORY_SECONDS]
                    self._write({**entry, "history": kept})
            return changes

    def cleanup_candidates(self, entries: Iterable[dict]) -> list[tuple[dict, str]]:
        """Suggest entries to archive from records alone; never try a credential."""
        entries = sorted(entries, key=lambda entry: (entry["changed"], entry["created"], entry["name"]), reverse=True)
        now, result = self.clock(), []
        accounts: dict[tuple[str, str], str] = {}
        values: dict[tuple[str, str], str] = {}
        for entry in entries:
            attributes = entry["attributes"]
            account = (attributes.get("url", ""), attributes.get("username", ""))
            value = (entry["kind"], entry["secret"][KINDS[entry["kind"]][0]])
            last = max(entry["created"], entry["changed"], entry["used"] or 0)
            if entry["kind"] == "login" and all(account) and account in accounts:
                result.append((entry, f"{accounts[account]} is a newer login for the same site and username"))
            elif entry["level"] == "open" and value in values:
                result.append((entry, f"Holds the same value as {values[value]}"))
            elif now - last >= STALE_SECONDS:
                result.append((entry, f"Not used or changed for {int((now - last) // 86400)} days"))
            if all(account):
                accounts.setdefault(account, entry["name"])
            if entry["level"] == "open":
                values.setdefault(value, entry["name"])
        return result

    def copied_from_owner(self) -> dict[str, str]:
        """Map agent entries to an owner's entry that holds the same value."""
        owned = {entry["secret"][KINDS[entry["kind"]][0]]: entry["name"] for entry in self.active() if not is_agent(entry)}
        return {entry["id"]: owned[value] for entry in self.active()
                if is_agent(entry) and (value := entry["secret"][KINDS[entry["kind"]][0]]) in owned}


class UseLog:
    """A size-capped record of every use and decision, without values."""

    def __init__(self, path: str, *, max_bytes: int = 1024 * 1024, clock: Callable[[], float] = time.time):
        self.path, self.max_bytes, self.clock = path, max_bytes, clock
        self.lock = threading.Lock()

    def add(self, action: str, name: str, actor: str, **details) -> None:
        record = canonical({"at": int(self.clock()), "action": action, "name": name, "actor": actor, **details}) + "\n"
        with self.lock:
            try:
                if os.path.getsize(self.path) + len(record) > self.max_bytes:
                    os.replace(self.path, self.path + ".1")
            except FileNotFoundError:
                pass
            descriptor = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(record.encode())

    def read(self, *, name: str | None = None, offset: int = 0, limit: int = 50) -> tuple[list[dict], bool]:
        """Return the newest records first and whether older ones remain."""
        records: list[dict] = []
        for path in (self.path, self.path + ".1"):
            try:
                with open(path, encoding="utf-8") as stream:
                    lines = stream.readlines()
            except FileNotFoundError:
                continue
            for text in reversed(lines):
                try:
                    record = json.loads(text)
                except ValueError:
                    continue
                if name is None or record.get("name") == name:
                    records.append(record)
                    if len(records) > offset + limit:
                        return records[offset:offset + limit], True
        return records[offset:offset + limit], False

"""Read and write stored secrets in files: encrypted backups, CSV and NAME=value lines."""

from __future__ import annotations

from collections.abc import Callable, Iterable
import csv
import io
import json
import os
import re
import subprocess
import tempfile
from urllib.parse import urlsplit

from lib.secret_store import (
    NAME_PATTERN, KINDS, MAX_DESCRIPTION, SecretError, decode, encode, line, validate_attributes, validate_group, validate_level,
    validate_name, validate_secret,
)

BACKUP_FORMAT = "basaltwater-secrets"
MAX_IMPORT_BYTES = 1024 * 1024
MAX_IMPORT_ENTRIES = 500
LOOKUP_NAMES = 25  # Even the longest names fit one broker message.
CSV_FIELDS = ("name", "url", "username", "password", "note")
# Column names that browsers and password managers use for the same thing.
_COLUMNS = {
    "name": ("name", "title", "account"),
    "url": ("url", "login_uri", "website", "uri", "web site"),
    "username": ("username", "login_username", "user name", "login name", "login"),
    "password": ("password", "login_password"),
    "notes": ("note", "notes", "extra", "comments"),
    "totp": ("totp", "login_totp", "otpauth", "otp", "otpurl"),
}
_ASSIGNMENT = re.compile(r"(?:export\s+)?([A-Za-z_][A-Za-z0-9_.-]*)\s*=\s*(.*)\Z")


def slug(text: str) -> str:
    """Turn a title or variable into a valid entry name."""
    parts = (re.sub(r"[^a-z0-9._-]+", "-", part).strip("-._")[:63].rstrip("-._") for part in text.lower().split("/"))
    return "/".join([part for part in parts if part][:4]) or "imported"


def _unique(name: str, taken: set[str]) -> str:
    result, number = name, 2
    while result in taken:
        result, number = f"{name[:58].rstrip('/')}-{number}", number + 1
    taken.add(result)
    return result


def _from_csv(text: str) -> list[dict]:
    try:
        rows = list(csv.reader(io.StringIO(text), strict=True))
    except csv.Error:
        raise SecretError("The CSV file is not valid") from None
    header = [cell.strip().lower() for cell in rows[0]]
    positions = {field: next((header.index(name) for name in names if name in header), None) for field, names in _COLUMNS.items()}
    if positions["password"] is None:
        raise SecretError("The CSV file needs a header row with a password column")
    entries, taken = [], set()
    for row in rows[1:]:
        cells = {field: row[index].strip() if field != "password" else row[index]
                 for field, index in positions.items() if index is not None and index < len(row)}
        if not cells.get("password"):
            continue
        # Some managers list several addresses in one cell.
        url = re.split(r"[\s,]+", cells.get("url", ""))[0]
        try:
            host = urlsplit(url).hostname or ""
        except ValueError:
            host = ""
        title = cells.get("name") or host or "imported"
        # Keep names exported from here. In any other title a slash is only punctuation.
        name = title if NAME_PATTERN.fullmatch(title) else slug(title.replace("/", " "))
        username = cells.get("username", "")
        if username and name in taken:
            name = slug(f"{name}-{username}")
        secret = {field: encode(cells[field]) for field in ("password", "totp", "notes") if cells.get(field)}
        entries.append({"name": _unique(name, taken), "kind": "login", "description": title[:MAX_DESCRIPTION] if title != name else "",
                        "attributes": {"url": url[:500], "username": username}, "secret": secret})
    return entries


def _from_lines(text: str) -> list[dict]:
    entries, taken = [], set()
    for number, item in enumerate(text.splitlines(), 1):
        item = item.strip()
        if not item or item.startswith("#"):
            continue
        match = _ASSIGNMENT.match(item)
        if not match:
            raise SecretError(f"Line {number} is not NAME=value. Quote or import longer values one at a time")
        value = match[2]
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        if value:
            entries.append({"name": _unique(slug(match[1]), taken), "kind": "value", "description": "", "attributes": {},
                            "secret": {"value": encode(value)}})
    return entries


def _from_backup(value: dict) -> tuple[list[dict], dict[str, dict]]:
    if value.get("version") != 1 or not isinstance(value.get("secrets"), list) or not isinstance(value.get("groups"), dict):
        raise SecretError("This backup was made by a version that this one cannot read")
    keys = {"name", "kind", "group", "description", "attributes", "level", "limit", "expires", "secret"}
    if any(not isinstance(item, dict) or set(item) != keys for item in value["secrets"]):
        raise SecretError("The backup is damaged")
    groups = {validate_group(name): {"description": line(item["description"], "Description", MAX_DESCRIPTION),
                                     "level": validate_level(item["level"])} for name, item in value["groups"].items()}
    return value["secrets"], groups


def _checked(entry: dict, prefix: str) -> dict:
    name = entry["name"] if isinstance(entry.get("name"), str) else ""
    try:
        if entry["kind"] not in KINDS:
            raise SecretError("Unknown kind")
        return {**entry, "name": validate_name(f"{prefix}/{name}" if prefix else name),
                "attributes": validate_attributes(entry["attributes"]), "secret": validate_secret(entry["kind"], entry["secret"])}
    except SecretError as exc:
        raise SecretError(f"{name[:80]}: {exc}") from None
    except (KeyError, TypeError):
        raise SecretError("The backup is damaged") from None


def is_encrypted(data: bytes) -> bool:
    # Binary OpenPGP data starts with a byte that no UTF-8 text can start with.
    return bool(data) and 0x80 <= data[0] < 0xC0 or data.startswith(b"-----BEGIN PGP MESSAGE-----")


def parse(data: bytes, *, prefix: str = "", passphrase: str = "", run: Callable = subprocess.run) -> tuple[list[dict], dict[str, dict]]:
    """Read any supported file as entries to create and the groups a backup needs."""
    if len(data) > MAX_IMPORT_BYTES:
        raise SecretError(f"The file is larger than {MAX_IMPORT_BYTES // 1024} KiB")
    if is_encrypted(data):
        data = decrypt(data, passphrase, run=run)
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise SecretError("The file is neither text nor an encrypted backup") from None
    first = next((item for item in text.splitlines() if item.strip()), "")
    groups: dict[str, dict] = {}
    if first.lstrip().startswith("{"):
        try:
            value = json.loads(text)
            if not isinstance(value, dict) or value.get("format") != BACKUP_FORMAT:
                raise SecretError("This JSON file is not a Basaltwater backup")
            entries, groups = _from_backup(value)
        except SecretError:
            raise
        except (KeyError, RecursionError, TypeError, ValueError):
            raise SecretError("The backup is damaged") from None
    elif "," in first and "password" in first.lower() and "=" not in first:
        entries = _from_csv(text)
    else:
        entries = _from_lines(text)
    if not entries:
        raise SecretError("The file holds no secrets")
    if len(entries) > MAX_IMPORT_ENTRIES:
        raise SecretError(f"One file can hold at most {MAX_IMPORT_ENTRIES} secrets")
    entries = [_checked(entry, prefix.strip("/")) for entry in entries]
    if len({entry["name"] for entry in entries}) != len(entries):
        raise SecretError("The file names a secret twice")
    return entries, groups


# Moving entries through owner calls, for the Secrets page and the controller.
# call(name, arguments) sends one of them to the broker.

def collect(call: Callable[[str, dict], dict], group: str | None = None) -> tuple[list[dict], dict[str, dict]]:
    """Read every active entry with its secret; the broker logs each one."""
    entries: list[dict] = []
    while True:
        page = call("list", {"offset": len(entries), **({"group": group} if group is not None else {})})
        if page["total"] > MAX_IMPORT_ENTRIES:
            raise SecretError(f"One file can hold at most {MAX_IMPORT_ENTRIES} secrets. Export one group at a time")
        entries += page["secrets"]
        if not page["more"] or not page["secrets"]:
            break
    if not entries:
        raise SecretError("There is nothing to export")
    for entry in entries:
        entry["secret"] = call("reveal", {"id": entry["id"], "action": "exported"})["secret"]
    return entries, call("overview", {})["groups"]


def existing(call: Callable[[str, dict], dict], names: list[str]) -> dict[str, dict]:
    found: dict[str, dict] = {}
    for start in range(0, len(names), LOOKUP_NAMES):
        found.update(call("lookup", {"names": names[start:start + LOOKUP_NAMES]})["found"])
    return found


def add_all(call: Callable[[str, dict], dict], entries: list[dict], groups: dict[str, dict], *, group: str = "",
            level: str | None = None, replace: bool = False, now: float) -> dict:
    """Create imported entries. Report each problem and continue with the rest."""
    present, known = existing(call, [entry["name"] for entry in entries]), set(call("overview", {})["groups"])
    for name in sorted(groups.keys() - known):
        call("group", {"name": name, "description": groups[name]["description"], "level": groups[name]["level"], "new": True})
    result: dict = {"added": 0, "replaced": 0, "skipped": 0, "problems": []}
    for entry in entries:
        expires = entry.get("expires")
        try:
            if match := present.get(entry["name"]):
                if not replace or match["kind"] != entry["kind"]:
                    result["skipped"] += 1
                    continue
                call("update", {"id": match["id"], "revision": match["revision"], "secret": entry["secret"]})
                result["replaced"] += 1
                continue
            attributes = {key: value for key, value in entry["attributes"].items() if key != "public_key"}
            call("create", {"name": entry["name"], "kind": entry["kind"], "secret": entry["secret"], "imported": True,
                            "description": entry["description"], "attributes": attributes, "group": entry.get("group") or group,
                            "level": entry.get("level") or level, "limit": entry.get("limit"),
                            "lifetime": max(60, int(expires - now)) if expires else None})
            result["added"] += 1
        except ValueError as exc:
            result["problems"].append(f"{entry['name']}: {exc}")
    return result


def backup(entries: Iterable[dict], groups: dict[str, dict]) -> bytes:
    """Write everything needed to recreate entries on another machine."""
    items = [{**{key: entry[key] for key in ("name", "kind", "group", "description", "level", "limit", "expires", "secret")},
              "attributes": {key: value for key, value in entry["attributes"].items() if key != "public_key"}} for entry in entries]
    used = {item["group"] for item in items}
    kept = {name: {"description": group["description"], "level": group["level"]} for name, group in groups.items() if name in used}
    return json.dumps({"format": BACKUP_FORMAT, "version": 1, "groups": kept, "secrets": items}, indent=1).encode()


def to_csv(entries: Iterable[dict]) -> tuple[bytes, int]:
    """Write logins and text values for a password manager. Return how many did not fit."""
    output, skipped = io.StringIO(), 0
    writer = csv.writer(output)
    writer.writerow(CSV_FIELDS)
    for entry in entries:
        value = decode(entry["secret"][KINDS[entry["kind"]][0]])
        try:
            if entry["kind"] not in {"login", "value"}:
                raise UnicodeError
            password = value.decode("utf-8")
        except UnicodeError:
            skipped += 1
            continue
        notes = decode(entry["secret"]["notes"]).decode() if "notes" in entry["secret"] else entry["description"]
        writer.writerow([entry["name"], entry["attributes"].get("url", ""), entry["attributes"].get("username", ""), password, notes])
    return output.getvalue().encode(), skipped


def _gpg(arguments: list[str], data: bytes, passphrase: str, failure: str, run: Callable) -> bytes:
    if not passphrase or "\n" in passphrase or "\r" in passphrase:
        raise SecretError("Enter the backup's passphrase on one line")
    # The passphrase goes through a pipe, never an argument or a file.
    reader, writer = os.pipe()
    try:
        with tempfile.TemporaryDirectory(prefix="secret-gpg-") as home:
            os.write(writer, passphrase.encode() + b"\n")
            os.close(writer)
            writer = -1
            result = run(["gpg", "--homedir", home, "--batch", "--quiet", "--no-tty", "--no-autostart", "--pinentry-mode", "loopback",
                          "--passphrase-fd", str(reader), *arguments], input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                         timeout=60, check=False, pass_fds=(reader,))
    except FileNotFoundError:
        raise SecretError("Encrypted backups need the gpg package") from None
    except (OSError, subprocess.SubprocessError):
        raise SecretError(failure) from None
    finally:
        os.close(reader)
        if writer >= 0:
            os.close(writer)
    if result.returncode:
        raise SecretError(failure)
    return result.stdout


def encrypt(data: bytes, passphrase: str, *, run: Callable = subprocess.run) -> bytes:
    if len(passphrase) < 12:
        raise SecretError("Use a passphrase of at least 12 characters. Nothing else protects the file")
    return _gpg(["--symmetric", "--cipher-algo", "AES256", "--s2k-digest-algo", "SHA512", "--s2k-count", "65011712"],
                data, passphrase, "The backup could not be encrypted", run)


def decrypt(data: bytes, passphrase: str, *, run: Callable = subprocess.run) -> bytes:
    result = _gpg(["--max-output", str(4 * MAX_IMPORT_BYTES), "--decrypt"], data, passphrase,
                  "The file could not be decrypted. Check the passphrase", run)
    if len(result) > 4 * MAX_IMPORT_BYTES:
        raise SecretError("The decrypted backup is too large")
    return result

"""Manage a host's stored secrets as its owner, over root SSH."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
import getpass
import json
import os
import subprocess
import sys
import time

from lib.lazy_imports import lazy_names
from lib.tool_results import add_json_to_leaves, artifact, exception_issue, exit_status, failure, success, write_result

_SECRET_KINDS = ("login", "value", "ssh-key", "ssh-ca")
_SECRET_LEVELS = ("open", "guarded", "strict", "private")

__getattr__, _lazy = lazy_names(globals(), {
    "read_regular_file": ("lib.atomic_io", "read_regular_file"),
    "duration": ("lib.privilege_client", "duration"),
    "MAX_IMPORT_BYTES": ("lib.secret_formats", "MAX_IMPORT_BYTES"),
    "add_all": ("lib.secret_formats", "add_all"),
    "backup": ("lib.secret_formats", "backup"),
    "collect": ("lib.secret_formats", "collect"),
    "encrypt": ("lib.secret_formats", "encrypt"),
    "existing": ("lib.secret_formats", "existing"),
    "is_encrypted": ("lib.secret_formats", "is_encrypted"),
    "parse": ("lib.secret_formats", "parse"),
    "to_csv": ("lib.secret_formats", "to_csv"),
    "KINDS": ("lib.secret_store", "KINDS"),
    "LEVELS": ("lib.secret_store", "LEVELS"),
    "SecretError": ("lib.secret_store", "SecretError"),
    "encode": ("lib.secret_store", "encode"),
})


def _parse_duration(value: str):
    return _lazy("duration")(value)

WORKER = "/opt/basaltwater/common/service_tools/secret_controller.py"
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
Call = Callable[[str, dict], dict]


def add_secret_control_parser(subparsers) -> None:
    parser = subparsers.add_parser("secrets", help="Manage secrets stored on a host with the privilege broker")
    actions = parser.add_subparsers(dest="secrets_command", required=True)
    listing = actions.add_parser("list", help="List stored secrets without their values")
    put = actions.add_parser("set", help="Add a secret or replace its value")
    load = actions.add_parser("import", help="Add secrets from a backup, a password manager's CSV or NAME=value lines")
    save = actions.add_parser("export", help="Write secrets to an encrypted backup or a CSV file")
    for action in (listing, put, load, save):
        action.add_argument("host", help="Saved host, or localhost when run as root there")
        action.add_argument("--ssh-key")
    listing.add_argument("query", nargs="*", metavar="WORD")
    listing.add_argument("--archived", action="store_true")
    put.add_argument("name", metavar="NAME")
    source = put.add_mutually_exclusive_group()
    source.add_argument("--file", metavar="PATH", help="Read the value from a file, or - for standard input. Default: ask for it")
    source.add_argument("--generate", action="store_true")
    put.add_argument("--kind", choices=_SECRET_KINDS, default="value")
    put.add_argument("--description")
    put.add_argument("--username")
    put.add_argument("--url")
    put.add_argument("--host-name", action="append", metavar="NAME", help="Host the secret is for; repeat for more")
    put.add_argument("--principal", action="append", metavar="ACCOUNT", help="Account that an SSH authority may certify; repeat for more")
    put.add_argument("--expires", type=_parse_duration, metavar="DURATION")
    load.add_argument("file", metavar="FILE")
    load.add_argument("--prefix", default="", help="Put this before each name")
    load.add_argument("--replace", action="store_true", help="Replace the value of secrets that already exist")
    save.add_argument("--output", required=True, metavar="PATH", help="File to create")
    save.add_argument("--csv", action="store_true", help="Write logins and values as unencrypted CSV instead")
    for action in (put, load):
        action.add_argument("--level", choices=_SECRET_LEVELS)
    for action in (listing, put, load, save):
        action.add_argument("--group", metavar="NAME")
    for action in (load, save):
        action.add_argument("--passphrase-file", metavar="PATH", help="Default: ask for the passphrase")
    add_json_to_leaves(parser)


@contextmanager
def connect(host: str, key: str | None, *, popen: Callable = subprocess.Popen) -> Iterator[Call]:
    """Keep one connection open for every call of a command."""
    if host in LOCAL_HOSTS:
        command = ["/usr/bin/python3", "-I", WORKER]
    else:
        from lib.cache import load_setup_command
        from lib.ssh_utils import build_ssh_command, workspace_pinned_ssh

        config = load_setup_command(host)
        with workspace_pinned_ssh(config.host if config and config.hosted_node else None):
            command = [*build_ssh_command(config.host if config else host, "root", key or (config.ssh_key if config else None),
                                          batch_mode=True), f"/usr/bin/python3 -I {WORKER}"]
    with popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as process:
        def call(name: str, arguments: dict) -> dict:
            try:
                process.stdin.write(json.dumps({"call": name, "arguments": arguments}, separators=(",", ":")) + "\n")
                process.stdin.flush()
                response = json.loads(process.stdout.readline())
            except (OSError, ValueError):
                # Closing retries the unsent line, whose error would replace this one.
                with suppress(OSError):
                    process.stdin.close()
                raise OSError("The host did not answer. Check root SSH access and that its Basaltwater version has the secret store") from None
            if response.get("ok") is not True:
                raise _lazy("SecretError")(response.get("error") or "The host refused this call")
            return response["result"]

        yield call


def _passphrase(path: str | None, *, repeat: bool) -> str:
    if path:
        return _lazy("read_regular_file")(path, max_bytes=4096, label="Passphrase").decode("utf-8").rstrip("\r\n")
    passphrase = getpass.getpass("Backup passphrase: ")
    if repeat and passphrase != getpass.getpass("Repeat passphrase: "):
        raise ValueError("The passphrases do not match")
    return passphrase


def _value(args: argparse.Namespace) -> bytes:
    if args.file:
        from lib.secret_client import read_secret

        return read_secret(args.file)
    if not sys.stdin.isatty():
        raise ValueError("Use --file - to read the value from standard input")
    kinds = _lazy("KINDS")
    return getpass.getpass(f"{kinds[args.kind][0].replace('_', ' ').capitalize()}: ").encode()


def _set(call: Call, args: argparse.Namespace) -> dict:
    match = _lazy("existing")(call, [args.name]).get(args.name)
    if match and match["kind"] != args.kind:
        raise ValueError(f"{args.name} is a {match['kind']}. Pass --kind {match['kind']} to replace its value")
    given = {"description": args.description, "group": args.group, "level": args.level, "lifetime": args.expires}
    arguments = {key: value for key, value in given.items() if value is not None}
    attributes = {"username": args.username, "url": args.url, "hosts": args.host_name, "principals": args.principal}
    if attributes := {key: value for key, value in attributes.items() if value is not None}:
        arguments["attributes"] = attributes
    kinds = _lazy("KINDS")
    arguments.update({"generate": True} if args.generate else {"secret": {kinds[args.kind][0]: _lazy("encode")(_value(args))}})
    if match:
        return {**call("update", {"id": match["id"], "revision": match["revision"], **arguments}), "replaced": True}
    return {**call("create", {"name": args.name, "kind": args.kind, **arguments}), "replaced": False}


def _perform(call: Call, args: argparse.Namespace) -> dict:
    if args.secrets_command == "list":
        rows: list[dict] = []
        while True:
            page = call("list", {"query": " ".join(args.query), "archived": args.archived, "offset": len(rows),
                                 **({"group": args.group} if args.group else {})})
            rows += page["secrets"]
            if not page["more"] or not page["secrets"]:
                return {"secrets": rows}
    if args.secrets_command == "set":
        return _set(call, args)
    if args.secrets_command == "import":
        data = _lazy("read_regular_file")(args.file, max_bytes=_lazy("MAX_IMPORT_BYTES"), label="Import")
        passphrase = _passphrase(args.passphrase_file, repeat=False) if _lazy("is_encrypted")(data) else ""
        entries, groups = _lazy("parse")(data, prefix=args.prefix, passphrase=passphrase)
        return _lazy("add_all")(call, entries, groups, group=args.group or "", level=args.level, replace=args.replace, now=time.time())
    if os.path.lexists(args.output):
        raise ValueError("The output file already exists")
    passphrase = "" if args.csv else _passphrase(args.passphrase_file, repeat=True)
    entries, groups = _lazy("collect")(call, args.group)
    data, skipped = _lazy("to_csv")(entries) if args.csv else (_lazy("encrypt")(_lazy("backup")(entries, groups), passphrase), 0)
    with open(os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "wb") as stream:
        stream.write(data)
    media = "text/csv" if args.csv else "application/pgp-encrypted"
    return {"exported": len(entries) - skipped, "left_out": skipped, "artifacts": [artifact("secrets", args.output, media)]}


def _print(action: str, result: dict) -> None:
    if action == "list":
        for row in result["secrets"]:
            print(f"{row['name']}  {row['kind']}, {row['level']}" + (f", {row['group']}" if row["group"] else "")
                  + (f"\n    {row['description']}" if row["description"] else ""))
        if not result["secrets"]:
            print("No secrets.")
    elif action == "set":
        print(f"{'Replaced' if result['replaced'] else 'Added'} {result['name']}")
    elif action == "import":
        print(f"Added {result['added']}, replaced {result['replaced']}, skipped {result['skipped']}")
        for problem in result["problems"]:
            print(problem, file=sys.stderr)
    else:
        print(f"Exported {result['exported']} secrets to {result['artifacts'][0]['path']}")
        if result["left_out"]:
            print(f"{result['left_out']} keys or binary values do not fit a CSV file and were left out", file=sys.stderr)


def run_secret_control_command(args: argparse.Namespace) -> int:
    try:
        with connect(args.host, args.ssh_key) as call:
            result = _perform(call, args)
        problems = result.get("problems")
        result = failure("import_incomplete", "Some secrets were not added", stage="import", effect="partial", **result) if problems else success(**result)
    except (OSError, ValueError, EOFError, subprocess.SubprocessError) as exc:
        fields = {} if args.secrets_command in {"list", "export"} else {"stage": args.secrets_command, "effect": "none" if isinstance(
            exc, ValueError) else "unknown"}
        result = failure(exception_issue(exc), str(exc), **fields)
        if not args.json:
            print(f"Secrets: {exc}", file=sys.stderr)
            return exit_status(result)
    if args.json:
        return write_result(result)
    _print(args.secrets_command, result)
    return exit_status(result)

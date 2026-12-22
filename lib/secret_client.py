"""Find, save and use the broker's stored secrets from an agent thread."""

from __future__ import annotations

import argparse
from collections.abc import Callable
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from typing import BinaryIO

from lib.atomic_io import read_regular_file
from lib.privilege_client import (
    PrivilegeBrokerUnavailable, PrivilegeRequestRejected, PrivilegeRequestUnconfirmed, _wait_for_request, duration, exchange,
)
from lib.secret_store import KINDS, MAX_SECRET_BYTES, decode, encode
from lib.tool_results import add_json_to_leaves, artifact, exception_issue, exit_status, failure, success, write_result

_ENVIRONMENT_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_ATTRIBUTE_FIELDS = ("username", "url")
_READ_ONLY = frozenset({"find", "show", "get", "grants", "cleanup"})
_ACCESS = {"now": "usable now", "ask": "needs approval", "no": "unavailable"}


class ApprovalNeeded(ValueError):
    """The owner has not allowed this thread to use a secret."""


def call(name: str, /, **arguments) -> dict:
    return exchange({"action": "secrets", "call": name, "arguments": arguments})


def current_project(run: Callable = subprocess.run) -> str:
    """Name the repository, so that its secrets are found from every worktree."""
    try:
        result = run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    path = result.stdout.strip() if result.returncode == 0 else ""
    name = os.path.basename(os.path.dirname(path) if os.path.basename(path) == ".git" else path.removesuffix(".git"))
    return name[:100] if name.isprintable() else ""


def read_secret(path: str) -> bytes:
    """Read a value from a file or standard input. One line loses its line ending."""
    data = (sys.stdin.buffer.read(MAX_SECRET_BYTES + 1) if path == "-" else
            read_regular_file(path, max_bytes=MAX_SECRET_BYTES, label="Secret"))
    if len(data) > MAX_SECRET_BYTES:
        raise ValueError(f"A secret can hold at most {MAX_SECRET_BYTES // 1024} KiB")
    single = data.removesuffix(b"\n").removesuffix(b"\r")
    return data if b"\n" in single else single


def add_secrets_parser(commands: argparse._SubParsersAction) -> None:
    parser = commands.add_parser("secrets", help="Find, save and use stored secrets, asking the owner where needed")
    actions = parser.add_subparsers(dest="secrets_command", required=True)

    def describing(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--username")
        sub.add_argument("--url", help="Where the secret is used")
        sub.add_argument("--host", action="append", metavar="NAME", help="Host it is for; repeat for more")
        sub.add_argument("--project", help="Project it belongs to, by default this repository's name")

    find = actions.add_parser("find", help="Search names and descriptions, never values")
    find.add_argument("query", nargs="*", metavar="WORD")
    find.add_argument("--group", metavar="NAME")
    find.add_argument("--archived", action="store_true", help="Search archived secrets instead")
    find.add_argument("--offset", type=int, default=0, help="Skip this many results")
    show = actions.add_parser("show", help="Describe one secret without its value")
    show.add_argument("name", metavar="NAME")
    show.add_argument("--archived", action="store_true")

    save = actions.add_parser("save", help="Store a secret that you created or were given, without approval")
    save.add_argument("name", metavar="agent/NAME")
    source = save.add_mutually_exclusive_group(required=True)
    source.add_argument("--generate", action="store_true", help="Create a random password, value or SSH key")
    source.add_argument("--file", metavar="PATH", help="Read the value from a file; use - for standard input")
    save.add_argument("--description", required=True, help="What it is for, so that later threads can find it")
    save.add_argument("--kind", choices=[kind for kind in KINDS if kind != "ssh-ca"], default="value")
    save.add_argument("--field", action="append", default=[], metavar="FIELD=PATH", help="Read a login's totp or any notes from a file")
    describing(save)
    save.add_argument("--level", choices=("open", "guarded"),
                      help="open lets every thread use it; guarded makes other threads ask. Default open, or guarded with --move")
    life = save.add_mutually_exclusive_group()
    life.add_argument("--expires", type=duration, metavar="DURATION", help="Archive it after this long, such as 30d")
    life.add_argument("--session", action="store_true", help="Archive it when this thread ends")
    save.add_argument("--replace", action="store_true", help="Replace the value of an existing secret; the earlier one stays restorable for 30 days")
    save.add_argument("--move", action="store_true", help="Delete the input files once the secret is saved")
    grouping = save.add_mutually_exclusive_group()
    grouping.add_argument("--group", metavar="NAME", help="Save into this group, which the thread must have access to")
    grouping.add_argument("--no-group", action="store_true", help="Do not join the group that this thread has access to")

    edit = actions.add_parser("edit", help="Change how a saved secret is described, its level or its lifetime")
    edit.add_argument("name", metavar="agent/NAME")
    edit.add_argument("--description")
    describing(edit)
    edit.add_argument("--level", choices=("guarded",), help="Make other threads ask for it")
    keep = edit.add_mutually_exclusive_group()
    keep.add_argument("--expires", type=duration, metavar="DURATION")
    keep.add_argument("--keep", action="store_true", help="Remove its expiry or its tie to one thread")

    get = actions.add_parser("get", help="Write one value to a new private file")
    get.add_argument("name", metavar="NAME")
    get.add_argument("--field", help="password, totp, notes, value or private_key; a totp gives its current code")
    get.add_argument("--output", required=True, metavar="PATH", help="File to create; use - only for a pipe, since output is recorded")

    run = actions.add_parser("exec", help="Run a command with secrets in its environment or an SSH key in an agent")
    run.add_argument("--env", action="append", default=[], metavar="ENV=NAME[:FIELD]",
                     help="Set ENV to a value, a username or a url; repeat for more. ENV=@NAME sets it to the path of a temporary private file")
    run.add_argument("--ssh", metavar="NAME", help="Offer this SSH key to the command through SSH_AUTH_SOCK")
    run.add_argument("--reason", help="If approval is needed, request it for this reason and wait")
    run.add_argument("--wait", type=duration, default=3600, metavar="DURATION", help="How long to wait for that approval, default 1h")
    run.add_argument("argv", nargs=argparse.REMAINDER, metavar="-- COMMAND", help="Command and arguments, passed exactly")

    request = actions.add_parser("request", help="Ask the owner for one secret or a whole group")
    target = request.add_mutually_exclusive_group(required=True)
    target.add_argument("name", nargs="?", metavar="NAME")
    target.add_argument("--group", metavar="NAME")
    request.add_argument("--reason", required=True)
    request.add_argument("--duration", type=duration, metavar="DURATION", help="Default 8h, or less where the secret allows less")
    request.add_argument("--account", action="store_true", help="Ask for every thread and scheduled task, not only this thread")
    request.add_argument("--review-window", type=duration, metavar="DURATION", help="Time available for approval")
    request.add_argument("--wait", type=duration, metavar="DURATION", help="Wait this long for the decision")
    actions.add_parser("grants", help="Show what this thread has access to")
    release = actions.add_parser("release", help="Give up access early")
    release.add_argument("id", nargs="?", metavar="GRANT_ID", help="Default: everything granted to this thread")

    archive = actions.add_parser("archive", help="Put away secrets that are no longer used")
    archive.add_argument("names", nargs="+", metavar="NAME")
    archive.add_argument("--reason", required=True)
    archive.add_argument("--propose", action="store_true", help="Ask the owner to archive ones that this thread cannot")
    restore = actions.add_parser("restore", help="Bring back an archived secret, or an earlier value")
    restore.add_argument("name", metavar="agent/NAME")
    restore.add_argument("--previous", action="store_true", help="Restore the value before the latest replacement")
    actions.add_parser("cleanup", help="List secrets worth archiving and why, without testing any")

    certify = actions.add_parser("certify", help="Get a short-lived SSH certificate for a public key")
    certify.add_argument("name", metavar="AUTHORITY")
    certify.add_argument("--key", required=True, metavar="PUBLIC_KEY_FILE")
    certify.add_argument("--principal", action="append", metavar="ACCOUNT", help="Default: every account the authority allows")
    certify.add_argument("--duration", type=duration, metavar="DURATION")
    certify.add_argument("--output", metavar="PATH", help="Default: beside the key, ending in -cert.pub")
    for name, action in actions.choices.items():
        if name != "exec":
            add_json_to_leaves(action)


def _attributes(args: argparse.Namespace, *, project: str = "") -> dict:
    given = {"username": args.username, "url": args.url, "hosts": args.host,
             "project": args.project if args.project is not None else project or None}
    return {key: value for key, value in given.items() if value is not None}


def _save(args: argparse.Namespace) -> dict:
    primary, secret, files = KINDS[args.kind][0], {}, []
    for item in ([f"{primary}={args.file}"] if args.file else []) + args.field:
        name, separator, path = item.partition("=")
        if not separator or not path or name not in KINDS[args.kind] or name in secret:
            raise ValueError(f"--field takes FIELD=PATH, once per field, with one of: {', '.join(KINDS[args.kind][1:])}")
        secret[name] = encode(read_secret(path))
        files.append(path)
    if files.count("-") > 1 or args.move and (not files or "-" in files):
        raise ValueError("--move needs input files to delete" if args.move else "Only one field can come from standard input")
    arguments = {"name": args.name, "kind": args.kind, "description": args.description, "secret": secret,
                 "attributes": _attributes(args, project=current_project()), "level": args.level or ("guarded" if args.move else None)}
    for key in ("generate", "session", "replace", "no_group"):
        if getattr(args, key):
            arguments[key] = True
    if args.expires is not None:
        arguments["lifetime"] = args.expires
    if args.group:
        arguments["group"] = args.group
    result = call("save", **arguments)
    kept = []
    for path in files if args.move else []:
        try:
            os.unlink(path)
        except OSError:
            kept.append(path)
    return {"secret": result, **({"not_deleted": kept} if kept else {})}


def _create_private(path: str) -> BinaryIO:
    return open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "wb")


def _get(args: argparse.Namespace) -> dict | None:
    if args.output == "-" and args.json:
        raise ValueError("Use --output with a file for a JSON result")
    arguments = {"name": args.name, **({"field": args.field} if args.field else {})}
    if args.output == "-":
        sys.stdout.buffer.write(decode(call("read", **arguments)["value"]))
        sys.stdout.buffer.flush()
        return None
    if os.path.lexists(args.output):
        raise ValueError("The output file already exists")
    # The file comes first: a strict secret that was read cannot be read again.
    with _create_private(args.output) as stream:
        try:
            result = call("read", **arguments)
            stream.write(decode(result["value"]))
        except BaseException:
            os.unlink(args.output)
            raise
    return {"name": args.name, "field": result["field"], "artifacts": [artifact("secret", args.output, "application/octet-stream")]}


def _request(arguments: dict, wait: int | None) -> dict:
    """Submit a request and report its review page before waiting."""
    request = call("request", **arguments)
    if wait is None:
        return request
    print(f"Waiting for approval: {request['review_url']}", file=sys.stderr, flush=True)
    outcome = _wait_for_request(request["id"], "completion", wait)
    return {**request, "state": outcome["state"], "execution": outcome.get("execution"),
            **{key: outcome[key] for key in ("issue", "error") if key in outcome}}


def _refusal(request: dict) -> str:
    detail = (request.get("execution") or {}).get("failure")
    return request.get("error") or detail or f"The request is {request['state']}"


def _bindings(items: list[str]) -> list[tuple[str, str, str | None, bool]]:
    result = []
    for item in items:
        variable, separator, name = item.partition("=")
        name, _, field = name.removeprefix("@").partition(":")
        if not separator or not _ENVIRONMENT_NAME.match(variable) or not name:
            raise ValueError("--env takes ENV=NAME, ENV=NAME:FIELD or ENV=@NAME")
        result.append((variable, name, field or None, item[len(variable) + 1:].startswith("@")))
    return result


def _authorize(names: list[str], reason: str | None, wait: int) -> None:
    waiting = [name for name in dict.fromkeys(names) if call("find", name=name)["secrets"][0]["access"] != "now"]
    if waiting and not reason:
        raise ApprovalNeeded(f"{waiting[0]} needs approval. Add --reason WHY to request it and wait, or use: basaltw agent secrets request {waiting[0]} --reason WHY")
    deadline = time.monotonic() + wait
    for name in waiting:
        request = _request({"target": "entry", "name": name, "reason": reason}, max(1, int(deadline - time.monotonic())))
        if request["state"] != "succeeded":
            raise ApprovalNeeded(_refusal(request))


def _memory_directory() -> str | None:
    """Return a writable directory that never reaches the disk, or None for the usual one.

    XDG_RUNTIME_DIR can name another account's directory after `su` or `runuser`.
    """
    candidates = (os.environ.get("XDG_RUNTIME_DIR"), "/dev/shm")
    return next((path for path in candidates if path and os.path.isdir(path) and os.access(path, os.W_OK | os.X_OK)), None)


def _exec(args: argparse.Namespace) -> int:
    """Run the command, pass its exit code on and remove any files it was given."""
    bindings, argv = _bindings(args.env), args.argv[1:] if args.argv[:1] == ["--"] else args.argv
    if not argv or not bindings and not args.ssh:
        raise ValueError("Give at least one --env or --ssh, then -- and a command")
    if not shutil.which(argv[0]):
        raise ValueError(f"Command not found: {argv[0]}")
    _authorize([name for _variable, name, _field, _file in bindings] + ([args.ssh] if args.ssh else []), args.reason, args.wait)
    environment = dict(os.environ)
    # The directory comes first: a strict secret that was read cannot be read again.
    with tempfile.TemporaryDirectory(prefix="basaltw-secrets-", dir=_memory_directory()) as directory:
        for variable, name, field, as_file in bindings:
            if field in _ATTRIBUTE_FIELDS:
                value = call("find", name=name)["secrets"][0]["attributes"].get(field, "").encode()
                if not value:
                    raise ValueError(f"{name} has no {field}")
            else:
                value = decode(call("read", name=name, **({"field": field} if field else {}))["value"])
            if as_file:
                environment[variable] = os.path.join(directory, variable)
                with _create_private(environment[variable]) as stream:
                    stream.write(value)
            elif b"\0" in value:
                raise ValueError(f"{name} is binary. Use {variable}=@{name} to get it as a file")
            else:
                environment[variable] = os.fsdecode(value)
        if args.ssh:
            environment["SSH_AUTH_SOCK"] = call("sign", name=args.ssh)["socket"]
            environment.pop("SSH_AGENT_PID", None)
        child = subprocess.Popen(argv, env=environment)
        previous = signal.signal(signal.SIGTERM, lambda *_: child.terminate())
        try:
            while True:
                try:
                    code = child.wait()
                    return code if code >= 0 else 128 - code
                except KeyboardInterrupt:
                    # The terminal also interrupted the command, which decides what to do.
                    continue
        finally:
            signal.signal(signal.SIGTERM, previous)


def _certify(args: argparse.Namespace) -> dict:
    public = read_regular_file(args.key, max_bytes=16 * 1024, label="Public key").decode("utf-8")
    output = args.output or args.key.removesuffix(".pub") + "-cert.pub"
    result = call("certify", name=args.name, public_key=public.strip(), **({"principals": args.principal} if args.principal else {}),
                  **({"seconds": args.duration} if args.duration is not None else {}))
    with open(output, "w", encoding="ascii") as stream:
        stream.write(result.pop("certificate") + "\n")
    return {**result, "artifacts": [artifact("ssh_certificate", output, "text/plain")]}


def _perform(args: argparse.Namespace) -> dict | None:
    action = args.secrets_command
    if action in {"find", "show"}:
        if action == "show":
            return {"secret": call("find", name=args.name, archived=args.archived)["secrets"][0]}
        found = call("find", query=" ".join(args.query), project=current_project(), archived=args.archived, offset=args.offset,
                     **({"group": args.group} if args.group else {}))
        more = {"output_truncated": True, "next_offset": args.offset + len(found["secrets"])} if found.pop("more") else {}
        return {**found, **more}
    if action == "save":
        return _save(args)
    if action == "get":
        return _get(args)
    if action == "certify":
        return _certify(args)
    if action == "edit":
        changes = {"attributes": _attributes(args)} if _attributes(args) else {}
        changes.update({key: value for key, value in (("description", args.description), ("level", args.level),
                                                      ("lifetime", args.expires)) if value is not None})
        return {"secret": call("edit", name=args.name, **changes, **({"keep": True} if args.keep else {}))}
    if action == "request":
        arguments = {"target": "group" if args.group else "entry", "name": args.group or args.name, "reason": args.reason}
        arguments.update({key: value for key, value in (("seconds", args.duration), ("review_seconds", args.review_window),
                                                        ("scope", "account" if args.account else None)) if value is not None})
        return _request(arguments, args.wait)
    if action == "archive" and args.propose:
        return call("propose-archive", names=args.names, reason=args.reason)
    if action == "archive":
        return call("archive", names=args.names, reason=args.reason)
    if action == "restore":
        return {"secret": call("restore", name=args.name, **({"previous": True} if args.previous else {}))}
    if action == "release":
        return call("release", **({"id": args.id} if args.id else {}))
    result = call(action)
    if result.pop("more", False):
        result["output_truncated"] = True
    return result


def _moment(value: float | None) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(value)) if value else "never"


def _describe(row: dict) -> str:
    state = "archived" if row.get("archived") else _ACCESS[row["access"]]
    return f"{row['name']}  {row['kind']}, {row['level']}, {state}" + (f"\n    {row['description']}" if row["description"] else "")


def _print(action: str, result: dict) -> None:
    if action == "find":
        for row in result["secrets"]:
            print(_describe(row))
        if not result["secrets"]:
            print("No matching secrets.")
        for name, description in result["groups"].items():
            print(f"Group {name}" + (f": {description}" if description else ""))
        if "next_offset" in result:
            print(f"More results: add --offset {result['next_offset']}")
    elif "secret" in result:
        row = result["secret"]
        print(_describe(row))
        details = {"Group": row["group"], "Saved by": row["creator"], "Fields": ", ".join(row["fields"]),
                   **{key.replace("_", " ").capitalize(): ", ".join(value) if isinstance(value, list) else value
                      for key, value in row["attributes"].items()},
                   "Changed": _moment(row["changed"]), "Last used": _moment(row["used"]),
                   "Expires": _moment(row["expires"]) if row["expires"] else ""}
        for label, value in details.items():
            if value:
                print(f"    {label}: {value}")
        for path in result.get("not_deleted", ()):
            print(f"Could not delete {path}. Remove it yourself", file=sys.stderr)
    elif action in {"request", "archive"} and "state" in result:
        print(f"{result['id']}: {result['state']}\nReview on your own device: {result['review_url']}")
    elif action == "archive":
        print("Archived: " + ", ".join(result["archived"]))
    elif action == "grants":
        for row in result["grants"]:
            print(f"{row['id']}  {row['target']} until {_moment(row['expires'])}: {', '.join(row['secrets']) or 'nothing left'}")
        if not result["grants"]:
            print("This thread has no approved access.")
    elif action == "release":
        print(f"Released {len(result['released'])} grants.")
    elif action == "cleanup":
        for row in result["candidates"]:
            print(f"{row['name']}  {row['why']}" + ("" if row["can_archive"] else " (the owner decides)"))
        if not result["candidates"]:
            print("Nothing to clean up.")
    else:
        print("Saved " + ", ".join(item["path"] for item in result["artifacts"]))


def run_secrets_command(args: argparse.Namespace) -> int:
    action, as_json = args.secrets_command, getattr(args, "json", False)
    try:
        if action == "exec":
            return _exec(args)
        result = _perform(args)
        if result is None:
            return 0
        if action == "request" and args.wait is not None and result["state"] != "succeeded":
            result = {**result, **failure(result.pop("issue", "request_not_approved"), _refusal(result), stage="request", effect="none")}
        else:
            result = success(**result)
        if as_json:
            return write_result(result)
        _print(action, result)
        if not result["ok"]:
            print(result["error"], file=sys.stderr)
        return exit_status(result)
    except (OSError, ValueError) as exc:
        issue = ("approval_needed" if isinstance(exc, ApprovalNeeded) else
                 "request_unconfirmed" if isinstance(exc, PrivilegeRequestUnconfirmed) else
                 "request_rejected" if isinstance(exc, PrivilegeRequestRejected) else
                 "broker_unavailable" if isinstance(exc, PrivilegeBrokerUnavailable) else exception_issue(exc))
        error = "The privilege broker is not running on this machine" if issue == "broker_unavailable" else str(exc)
        fields = {} if action in _READ_ONLY else {"stage": action, "effect": "unknown" if issue in {
            "request_unconfirmed", "operation_failed", "wait_timeout"} else "none"}
        result = failure(issue, error, **fields)
        if as_json:
            return write_result(result)
        print(f"Secrets: {error}", file=sys.stderr)
        return exit_status(result)

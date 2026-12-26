"""Stdlib parser and private-input recovery CLI; runtime imports stay lazy."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import stat
import sys


ACTIONS = {
    "users-list": "List people who can own devices",
    "users-create": "Create a person",
    "users-delete": "Delete a person who owns no devices",
    "nodes-list": "List enrolled devices and machines",
    "approve": "Approve one pending personal device by its Auth ID",
    "expire": "Expire a device so it must sign in again",
    "revoke": "Delete a device from the network",
}


def add_action_arguments(command: argparse.ArgumentParser, action: str, *, managed: bool = False) -> None:
    if action == "users-create":
        command.add_argument("--name", required=True)
    if action in {"users-delete", "expire", "revoke"}:
        command.add_argument("--id", required=True, help="Exact reviewed native numeric ID")
    if action == "approve":
        command.add_argument("--user", required=not managed,
                             help="Exact verified person's user name" + ("; optional when only one exists" if managed else ""))
        inputs = command.add_mutually_exclusive_group()
        if managed:
            inputs.add_argument("--code", help="Last 6 or more characters of the Auth ID on the device; prompts when omitted")
        inputs.add_argument("--auth-id-stdin", action="store_true")
        inputs.add_argument("--auth-id-file", help="Private owned Auth-ID file; never the ID itself")


def add_headscale_admin_parser(subparsers) -> argparse.ArgumentParser:
    parser = subparsers.add_parser("headscale-admin", help="Root local Headscale recovery")
    commands = parser.add_subparsers(dest="headscale_admin_action", required=True)
    for action, help_text in ACTIONS.items():
        command = commands.add_parser(action, help=help_text, description=help_text)
        command.add_argument("--dry-run", action="store_true")
        add_action_arguments(command, action)
    return parser


def _auth_id(args) -> str:
    from lib.headscale.admin import AdminError
    from lib.setup_directories import check_directory_path
    from lib.validation import validate_filesystem_path

    if args.auth_id_file:
        validate_filesystem_path(args.auth_id_file, must_exist=True)
        check_directory_path(os.path.dirname(os.path.abspath(args.auth_id_file)))
        fd = os.open(args.auth_id_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "r") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1
                    or info.st_mode & 0o077 or info.st_size > 130):
                raise AdminError("Unsafe private Auth-ID input")
            return stream.read(130).rstrip("\n")
    if args.auth_id_stdin:
        if sys.stdin.isatty():
            raise AdminError("Use the hidden terminal prompt for private TTY input")
        return sys.stdin.read(130).rstrip("\n")
    if not sys.stdin.isatty():
        raise AdminError("Select private Auth-ID stdin or file input")
    return getpass.getpass("Verified exact Auth ID: ")


def action_request(action: str, args: argparse.Namespace) -> tuple[str, dict]:
    """Map one command to its fixed native action, reading a private Auth ID last."""
    from lib.headscale.admin import validate_action

    native = {"approve": "register", "expire": "node_expire", "revoke": "node_delete"}.get(
        action, action.replace("-", "_"))
    parameters = {}
    if native == "users_create":
        parameters = {"name": args.name}
    elif native in {"users_delete", "node_expire", "node_delete"}:
        parameters = {"id": args.id}
    elif native == "register":
        parameters = {"user": args.user, "auth_id": _auth_id(args)}
    return native, validate_action(native, parameters)


def run_headscale_admin_command(args: argparse.Namespace) -> int:
    from lib.headscale.admin import AdminError, execute_admin_action
    from lib.concurrency import ResourceBusyError, ResourceLockSafetyError

    try:
        action, parameters = action_request(args.headscale_admin_action, args)
        if args.dry_run:
            # No native calls, lock creation, or credential echo.
            result = {"dry_run": True, "action": action,
                      "parameters": {k: v for k, v in parameters.items() if k != "auth_id"}}
        else:
            result = execute_admin_action(action, parameters)
        print(json.dumps(result))
        return 0
    except (AdminError, OSError, ValueError, EOFError, ResourceBusyError, ResourceLockSafetyError):
        print("Headscale operation unavailable or unconfirmed; reconcile before retry", file=sys.stderr)
        return 1

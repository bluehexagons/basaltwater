"""Controller authority and tagged enrollment commands, with private transport."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shlex
import sys


def add_headscale_management_parser(subparsers) -> argparse.ArgumentParser:
    from lib.headscale.admin_cli import ACTIONS, add_action_arguments

    help_text = "Manage saved networks, people, devices, access, machine enrollment and DNS hookup"
    parser = subparsers.add_parser("headscale-manage", help=help_text, description=help_text)
    commands = parser.add_subparsers(dest="headscale_management_action", required=True)
    for action, help_text in (
        ("bind", "Bind a saved network to a verified root SSH connection"),
        ("show", "Show the saved management connection"),
        ("remove", "Remove the local management connection"),
        ("enroll", "Enroll a prepared machine with approved service tags"),
        ("inspect", "Inspect retained enrollment and optional native metadata"),
        ("reconcile", "Recover an uncertain machine enrollment"),
        ("dns-publish", "Verify and publish an Unbound resolver using saved VM names"),
        ("dns-withdraw", "Verify withdrawal before retiring the DNS VM"),
        ("dns-inspect", "Show DNS publication and retained transaction state"),
        ("dns-reconcile", "Complete an exactly reviewed uncertain DNS attempt"),
        ("access", "Show or choose which enrolled systems can start connections"),
        ("check", "Check the public names, certificates and relay from this controller"),
        ("backup", "Copy the network's devices, keys and access policy to this controller"),
        ("restore", "Put a backup on a server that was set up again at the same names"),
        *{**ACTIONS, "approve": "Approve a waiting personal device by the code on its sign-in page"}.items(),
    ):
        command = commands.add_parser(action, help=help_text, description=help_text)
        command.add_argument("reference", help="Saved server name or stable ID")
        command.add_argument("--workspace")
        command.add_argument("--dry-run", action="store_true", help="Validate local inputs without connecting or changing state")
        if action in ACTIONS:
            add_action_arguments(command, action, managed=True)
        if action == "access":
            command.add_argument("--mode", choices=("personal", "shared"),
                                 help="personal: only personal devices start connections; "
                                      "shared: every enrolled system can reach every other")
        if action == "restore":
            command.add_argument("--from", dest="source", metavar="DIRECTORY", help="Backup directory (default: the newest that holds devices)")
            command.add_argument("-y", "--yes", action="store_true", help="Restore without prompting")
        if action == "dns-reconcile":
            command.add_argument("--expected-attempt", required=True, help="Absolute private JSON containing the exact inspected controller attempt")
        if action in {"dns-publish", "dns-withdraw"}:
            command.add_argument("--resolver", required=True, help="Exact saved resolver host or name")
            command.add_argument("--peer", required=True, help="Exact saved independent peer host or name")
        if action in {"bind", "enroll"}:
            prefix = "ssh" if action == "bind" else "target"
            command.add_argument("--" + prefix + "-host", required=True)
            command.add_argument("--" + prefix + "-key", required=True, help="Absolute private identity file path")
            command.add_argument("--" + prefix + "-known-hosts", required=True, help="Absolute existing pinned host-key file")
            command.add_argument("--" + prefix + "-port", type=int, default=22)
        if action == "enroll":
            command.add_argument("--tag", action="append", required=True, help="Explicit approved service tag; repeat")
        if action == "inspect":
            command.add_argument("--remote", action="store_true", help="Inspect safe native key/node metadata over authorized SSH")
        if action == "reconcile":
            command.add_argument("--expected-key-id", action="append", default=[])
            command.add_argument("--expected-node-id", action="append", default=[])
    return parser


def _approve(args: argparse.Namespace) -> int:
    """Match a device by the code its owner reads out; never guess one."""
    from lib.headscale import management
    from lib.headscale.pending import CODE_LENGTH

    management.resolve_management(args.reference, workspace=args.workspace)
    code = args.code
    if code is None:
        if not sys.stdin.isatty():
            print("Supply --code, --auth-id-stdin or --auth-id-file", file=sys.stderr)
            return 1
        code = input(f"Last {CODE_LENGTH} characters of the Auth ID on the device: ")
    try:
        result = management.approve_device(args.reference, code, args.user, workspace=args.workspace, dry_run=args.dry_run)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    reason = result.get("reason")
    if reason is None:
        print(json.dumps(result))
        return 0
    print({
        "user": "Choose the device owner with --user: " + (", ".join(result.get("users", [])) or "create one with users-create"),
        "missing": "No device waiting with that code. Codes expire after 15 minutes; reload the sign-in page on the device, "
                   "then use the new code or paste the whole command",
        "ambiguous": "Several waiting devices match. Enter more characters",
        "refused": "Headscale did not confirm the approval. Check nodes-list; if the device is missing, start its sign-in again",
    }[reason], file=sys.stderr)
    return 1


def _check(args: argparse.Namespace) -> int:
    from lib.headscale import management
    from lib.headscale.reachability import check_reachability
    from lib.headscale.registry import resolve_server

    server = resolve_server(args.reference, args.workspace)
    binding = management.resolve_management(args.reference, workspace=args.workspace)
    if args.dry_run:
        print(json.dumps({"dry_run": True, "endpoint": binding.endpoint}))
        return 0
    results = check_reachability(server.url, server.onboarding_url, binding.ssh.host)
    for result in results:
        print(f"{'✓' if result.ok else '⚠'} {result.message}")
    nodes = management.administer(args.reference, "nodes_list", {}, workspace=args.workspace)["nodes"]
    print(f"✓ Control server managed over SSH; {sum(node['online'] for node in nodes)} of {len(nodes)} enrolled systems online")
    try:
        status = management.inspect_status(args.reference, workspace=args.workspace)
    except (OSError, RuntimeError, ValueError):
        status = None
    _report_backup(server.id, server.name, [node["id"] for node in nodes], args.workspace,
                   recorded=status is None or status["backup"] is not None)
    healthy = _report_status(status)
    if healthy and all(result.ok for result in results):
        print("Test from outside too: turn off Wi-Fi on a phone and open a machine's address")
        return 0
    return 1


def _machines(count: int) -> str:
    return f"{count} machine" + ("" if count == 1 else "s")


def _report_status(status: dict | None) -> bool:
    """Add what only the server can see between setups."""
    if status is None:
        print("⚠ The server's own checks are unavailable; patch it to install them")
        return True
    for problem in status["problems"]:
        print(f"⚠ {problem['message']}")
    if not status["problems"] and status["checked"]:
        print("✓ The server's own checks pass")
    if not status["alerts"]:
        print("⚠ Nobody is told when a check fails; add a destination to the control server with --notify")
    if status.get("certificates"):
        print(f"✓ Public certificates are kept current for {_machines(status['certificates'])}")
    if status["version"] != status["newest"]:
        print(f"⚠ Headscale {status['version']} runs; patch the control server with --headscale-upgrade for {status['newest']}")
    return not status["problems"]


def _report_backup(server_id: str, name: str, nodes: list[str], workspace: str | None, *, recorded: bool) -> None:
    from lib.headscale.controller_backup import backup_time, list_backups, restore_hint, unsaved_devices

    hint = restore_hint(server_id, name, nodes, workspace=workspace)
    if hint:
        print(f"⚠ {hint}")
        return
    unsaved = unsaved_devices(server_id, nodes, workspace=workspace) if recorded else None
    command = f"basaltw headscale-manage backup {shlex.quote(name)}"
    if unsaved is None:
        print(f"⚠ No backup of this server on this controller: {command}")
        return
    taken = backup_time(list_backups(server_id, workspace=workspace)[-1])
    print(f"⚠ {unsaved} enrolled since the backup of {taken:%Y-%m-%d}: {command}" if unsaved
          else f"✓ Backed up here on {taken:%Y-%m-%d}")


def _backup(args: argparse.Namespace) -> int:
    from lib.headscale import controller_backup as backups
    from lib.headscale.management import administer, resolve_management

    binding = resolve_management(args.reference, workspace=args.workspace)
    if args.headscale_management_action == "backup":
        if args.dry_run:
            print(json.dumps({"dry_run": True, "endpoint": binding.endpoint}))
            return 0
        print(f"✓ Backed up to {backups.back_up(args.reference, workspace=args.workspace)}")
        print("  It holds the network's private keys. Copy it somewhere safe besides this computer")
        return 0
    saved = backups.default_backup(binding.server_id, workspace=args.workspace)
    if args.source is None and saved is None:
        print("No backup of this network on this controller; choose one with --from DIRECTORY", file=sys.stderr)
        return 1
    source = Path(os.path.abspath(os.path.expanduser(args.source))) if args.source else saved
    try:
        files, manifest = backups.read_backup(source, binding.endpoint)
    except (OSError, ValueError) as exc:
        print(f"Error: Cannot use {source}: {exc}", file=sys.stderr)
        return 1
    print(f"Backup: {source} (Headscale {manifest['version']}, {len(backups.saved_devices(source))} enrolled systems)")
    if args.dry_run:
        return 0
    nodes = administer(args.reference, "nodes_list", {}, workspace=args.workspace)["nodes"]
    print(f"This replaces the network on {binding.ssh.host}, which has {len(nodes)} enrolled systems now.\n"
          "Systems enrolled since the backup must join again. Systems revoked since then regain access.")
    if not args.yes and (not sys.stdin.isatty() or input("Restore? [y/N] ").strip().lower() not in {"y", "yes"}):
        print("Nothing changed." if sys.stdin.isatty() else "Nothing changed. Add --yes to restore without a prompt.")
        return 1
    reason = backups.restore(args.reference, files, workspace=args.workspace)
    if reason:
        print("Nothing changed: " + {
            "name": "the server uses other names than this backup",
            "version": "the server's Headscale version cannot read this backup; versions upgrade one minor step at a time",
        }.get(reason, "the server refused this backup's content"), file=sys.stderr)
        return 1
    nodes = administer(args.reference, "nodes_list", {}, workspace=args.workspace)["nodes"]
    print(f"✓ Restored {len(nodes)} enrolled systems; they reconnect within a few minutes")
    try:
        certified = backups.restore_certificates(args.reference, source, workspace=args.workspace)
    except (OSError, RuntimeError, ValueError):
        certified = 0
        print("⚠ Public certificates were not registered again. Patch each machine that had one")
    if certified:
        print(f"✓ Public certificates for {_machines(certified)} are being issued again")
    print("  Then patch the control server once, so its current addresses apply")
    return 0


def run_headscale_management_command(args: argparse.Namespace) -> int:
    from lib.headscale import management
    from lib.headscale.admin_cli import ACTIONS, action_request
    from lib.headscale.transport import SSHBinding

    try:
        action = args.headscale_management_action
        keywords = {"workspace": args.workspace}
        if action == "dns-reconcile":
            from lib.headscale.private import read_private
            from lib.headscale.dns_orchestration import reconcile_dns_attempt

            if not os.path.isabs(args.expected_attempt):
                raise ValueError("Absolute private attempt review required")
            result = reconcile_dns_attempt(args.reference, expected=read_private(args.expected_attempt),
                                           dry_run=args.dry_run, **keywords)
        elif action.startswith("dns-"):
            from lib.headscale.dns_orchestration import DNSPublicationExists, manage_dns
            try:
                result = manage_dns(args.reference, action=action.removeprefix("dns-"),
                                    resolver=getattr(args, "resolver", None), peer=getattr(args, "peer", None),
                                    dry_run=args.dry_run, **keywords)
            except DNSPublicationExists:
                print("DNS publication refused: an existing publication will not be reactivated; use dns-inspect and explicit headscale-dns inspect/reconcile", file=sys.stderr)
                return 1
        elif action == "check":
            return _check(args)
        elif action in {"backup", "restore"}:
            return _backup(args)
        elif action == "approve" and not (args.auth_id_stdin or args.auth_id_file):
            return _approve(args)
        elif action in ACTIONS:
            if action == "approve" and args.user is None:
                raise ValueError("Name the person who owns this device")
            # Check the saved authority before asking for a private Auth ID.
            management.resolve_management(args.reference, **keywords)
            result = management.administer(args.reference, *action_request(action, args),
                                           dry_run=args.dry_run, **keywords)
        elif action == "access":
            result = management.manage_access(args.reference, args.mode, dry_run=args.dry_run, **keywords)
            if args.mode and result.get("mode") == "custom":
                print("Custom access policy kept. Edit /etc/headscale/policy.hujson on the control server, check it with "
                      "headscale policy check --file, then run systemctl reload headscale", file=sys.stderr)
                return 1
        elif action == "bind":
            ssh = SSHBinding(args.ssh_host, args.ssh_key, args.ssh_known_hosts, args.ssh_port)
            result = management.bind_management(args.reference, ssh, dry_run=args.dry_run, **keywords).to_dict()
        elif action == "show":
            result = management.resolve_management(args.reference, **keywords).to_dict()
        elif action == "remove":
            management.remove_management(args.reference, dry_run=args.dry_run, **keywords)
            result = {"removed": not args.dry_run, "dry_run": args.dry_run}
        elif action == "enroll":
            target = SSHBinding(args.target_host, args.target_key, args.target_known_hosts, args.target_port)
            result = management.enroll_machine(args.reference, target, args.tag, dry_run=args.dry_run, **keywords)
        elif action == "inspect":
            management.resolve_management(args.reference, **keywords)
            result = {"enrollment": management.inspect_enrollment(**keywords)}
            if args.remote and not args.dry_run:
                result["native"] = management.inspect_management(args.reference, **keywords)
        else:
            result = management.reconcile_enrollment(args.reference, args.expected_key_id, args.expected_node_id,
                                                     dry_run=args.dry_run, **keywords)
        print(json.dumps(result))
        return 0
    except (OSError, ValueError, RuntimeError, TypeError, KeyError):
        print("Headscale management unavailable or unconfirmed; inspect retained state and use explicit DNS inspect/reconcile or enrollment recovery before retry", file=sys.stderr)
        return 1

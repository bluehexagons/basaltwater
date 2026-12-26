"""CLI for the Antistatic shared runner pilot."""

from __future__ import annotations

import argparse
import json
import subprocess

from lib.tool_results import exception_issue, exit_status, failure, from_report, success, write_result


def related(parser):
    parser.add_argument("--animator", help="Explicit Animator checkout")
    parser.add_argument("--translations", help="Explicit source catalog checkout")


def add_commands(commands):
    family = commands.add_parser("tests", help="Coordinate Antistatic tests across trusted Linux worktrees")
    actions = family.add_subparsers(dest="action", required=True)
    for action, description in (
        ("status", "List active, queued and recent runs, or read a single report"),
        ("wait", "Follow a run and return its outcome"),
        ("changed", "Plan and run test:changed"),
        ("encounters", "Play the game's declared encounter recipes through Animator"),
        ("windows", "Run the pinned Windows gate and supervised desktop smoke over SSH"),
    ):
        parser = actions.add_parser(action, help=description, allow_abbrev=False)
        parser.add_argument("--json", action="store_true")
        if action in ("status", "wait"):
            parser.add_argument("id", nargs="?" if action == "status" else None)
        if action in ("changed", "encounters"):
            parser.add_argument("repository", nargs="?", default=".")
            parser.add_argument("--queue-timeout", type=int, default=7200, metavar="SECONDS")
        if action == "wait":
            parser.add_argument("--timeout", type=int, default=3600, metavar="SECONDS")
        elif action == "changed":
            selection = parser.add_mutually_exclusive_group()
            selection.add_argument("--base")
            selection.add_argument("--path", action="append", default=[])
            reuse = parser.add_mutually_exclusive_group()
            reuse.add_argument("--reuse", action="store_true", help="Allow matching passes up to one hour old")
            reuse.add_argument("--fresh", action="store_true", help="Run even if the same gate just finished")
        elif action == "encounters":
            related(parser)
            parser.add_argument("--case", action="append", default=[])
            parser.add_argument("--draft-locale", help="Render this source catalog without changing installed files")
        elif action == "windows":
            parser.add_argument("--worker", required=True, help="Configured SSH host alias")
            parser.add_argument("--project", required=True, help="Absolute checkout path on the worker")
            parser.add_argument("--commit", required=True, help="Full expected game commit")
            parser.add_argument("--artifact", help="Absolute CI package ZIP path on the worker")
            parser.add_argument("--sha256", help="Expected digest of the exact ZIP")


def dispatch(args):
    if args.manifest_command == "check-t3-worktree":
        from lib.project_tests.checkouts import group
        if args.ref != "HEAD":
            raise ValueError("Grouped preflight checks each selected checkout at HEAD")
        return success(**group(args.repository, args.animator, args.translations, args.require_file))
    if args.action == "windows":
        from lib.project_tests.windows import dispatch_windows
        return dispatch_windows(args)
    from lib.project_tests import changed, encounters, queue
    from lib.project_tests.checkouts import checkout

    root = queue.store()
    if args.action == "status":
        with queue.guard(root):
            if args.id:
                return success(**queue.read(root, args.id))
            fields = ("id", "state", "kind", "game", "report", "created", "finished", "waiting_for")
            return success(runs=[{k: row[k] for k in fields if k in row} for row in queue.records(root)])
    if args.action == "wait":
        if not 1 <= args.timeout <= 86400:
            raise ValueError("Expected --timeout in 1..86400 seconds")
        report = queue.wait(root, args.id, args.timeout)
    else:
        if not 1 <= args.queue_timeout <= 86400:
            raise ValueError("Expected --queue-timeout in 1..86400 seconds")
        runner = changed if args.action == "changed" else encounters
        report = queue.submit(root, checkout(args.repository), args.action,
                              lambda *params: runner.run(*params, args), timeout=args.queue_timeout)
    if report["state"] == "failed":
        report.setdefault("stage", "execute")
        report.setdefault("effect", "partial")
    return from_report(report, ok=report["state"] in ("passed", "reused"),
                       issue="test_failed", error=f"Test run {report['state']}. See {report['report']}")


def run_command(args):
    try:
        result = dispatch(args)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        result = failure(exception_issue(exc), str(exc))
    if args.json:
        return write_result(result)
    if "runs" in result:
        for row in result["runs"]:
            waiting = f"waiting for {row['waiting_for']}" if row.get("waiting_for") else ""
            print(row["id"], row["state"], row["kind"], row["report"], waiting)
        if not result["runs"]:
            print("No test runs recorded.")
    else:
        print(json.dumps(result, indent=2))
    return exit_status(result)

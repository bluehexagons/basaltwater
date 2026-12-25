"""VM-local automation and recovery surface; human reviews are panel-only."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from typing import TYPE_CHECKING

from lib.lazy_imports import lazy_names

if TYPE_CHECKING:
    import http.client
    from lib.atomic_io import read_json_file
    from lib.publishing.workflow import Publishing
    from lib.publishing.archive import complete_archive, transfer_archive
    from lib.publishing.artifacts import complete_record
    from lib.publishing.auth import PublishingAuth, credential_paths, environment, executable
    from lib.publishing.build_recipe import BuildRecipeFailure
    from lib.publishing.github import ReleaseImportError
    from lib.publishing.store import file_lock, private_directory
    from lib.publishing.worker import work
    from lib.tool_results import failure, from_report, success, write_result
    from lib.validators import validate_steam_account_name

PROVIDERS = ("butler", "steamcmd")

_LAZY_IMPORTS: dict[str, tuple[str, str | None]] = {
    "http": ("http.client", None),
    "read_json_file": ("lib.atomic_io", "read_json_file"),
    "Publishing": ("lib.publishing.workflow", "Publishing"),
    "complete_archive": ("lib.publishing.archive", "complete_archive"),
    "transfer_archive": ("lib.publishing.archive", "transfer_archive"),
    "complete_record": ("lib.publishing.artifacts", "complete_record"),
    "PublishingAuth": ("lib.publishing.auth", "PublishingAuth"),
    "credential_paths": ("lib.publishing.auth", "credential_paths"),
    "environment": ("lib.publishing.auth", "environment"),
    "executable": ("lib.publishing.auth", "executable"),
    "BuildRecipeFailure": ("lib.publishing.build_recipe", "BuildRecipeFailure"),
    "ReleaseImportError": ("lib.publishing.github", "ReleaseImportError"),
    "file_lock": ("lib.publishing.store", "file_lock"),
    "private_directory": ("lib.publishing.store", "private_directory"),
    "work": ("lib.publishing.worker", "work"),
    "failure": ("lib.tool_results", "failure"),
    "from_report": ("lib.tool_results", "from_report"),
    "success": ("lib.tool_results", "success"),
    "write_result": ("lib.tool_results", "write_result"),
    "validate_steam_account_name": ("lib.validators", "validate_steam_account_name"),
}
__getattr__, _lazy = lazy_names(globals(), _LAZY_IMPORTS)


def _ensure_imports(*names: str) -> None:
    ns = globals()
    for name in names:
        if name not in ns:
            _lazy(name)


def add_publishing_subparser(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("publish", help="Manage VM game uploads and optional release writing", allow_abbrev=False)
    parser.add_argument("--json", action="store_true", help="Emit JSON (also accepted after the subcommand)")
    commands = parser.add_subparsers(dest="publish_command", required=True)
    for name in ("status", "projects", "jobs"):
        commands.add_parser(name)
    runs = commands.add_parser("runs")
    runs.add_argument("--id", metavar="JOB_ID", help="Read one retained run by its job ID")
    command = commands.add_parser("project", help="Configure a destination without credentials")
    command.add_argument("id")
    command.add_argument("repository", nargs="?", default="", help="Optional local project checkout")
    command.add_argument("provider", choices=PROVIDERS)
    command.add_argument("target")
    command.add_argument("--depot", default="")
    command.add_argument("--extra-depots", help="Comma-separated additional Steam DepotIDs; pass an empty string to clear")
    command.add_argument("--username", default="")
    command.add_argument("--record", default=".basaltwater/publishing-complete.json")
    command.add_argument("--hidden", action="store_true", help="Request hidden visibility when creating an itch.io channel")
    sources = command.add_mutually_exclusive_group()
    sources.add_argument("--build-root", default="", help="Completed export directory or mounted builder share")
    sources.add_argument("--archive-root", default="", help="Directory with completed ZIPs and publishing-archive.json")
    command.add_argument("--github-repository", default="", help="GitHub OWNER/REPO used for release archives")
    command.add_argument("--github-workflow", metavar="FILENAME", help="Filter panel build runs to a workflow such as release.yml")
    command.add_argument("--github-asset", default="", help="ZIP or tar.gz filename with optional {tag} or {version}")
    command.add_argument("--github-depot-asset", action="append", metavar="DEPOT_ID=FILENAME",
                         help="GitHub ZIP or tar.gz filename for a Steam depot; repeat for each depot or pass an empty string to clear")
    command.add_argument("--github-private", action="store_true", help="Require the VM's GitHub login (public releases can otherwise use anonymous access)")
    command.add_argument("--github-prerelease", action="store_true", help="Track published GitHub prereleases")
    command.add_argument("--github-unwrap", action="store_true", help="Remove the single outer archive directory")
    command.add_argument("--github-storage", metavar="MOUNT",
                         help="Override the GitHub archive mount. Omit to keep the saved mount or use the VM default for a new destination")
    command = commands.add_parser("complete", help="Atomically declare a completed build")
    command.add_argument("repository")
    command.add_argument("path")
    command.add_argument("build_id")
    command.add_argument("--record", default=".basaltwater/publishing-complete.json")
    command = commands.add_parser("archive-complete", help="Declare a versioned build ZIP available on a shared directory")
    command.add_argument("directory")
    command.add_argument("archive", help="Exact ZIP filename in the directory")
    command.add_argument("build_id")
    command = commands.add_parser("archive-transfer", help="Verify and copy a completed ZIP to the release share on its storage host")
    command.add_argument("source", help="Directory containing the completed ZIP and its record")
    command.add_argument("destination", help="Local, operator-owned directory served to the publisher")
    command.add_argument("--group", default="", help="Local group granted read access to the ZIP and its record")
    command = commands.add_parser("submit", help="Package a completed export and send it to a managed SMB inbox")
    command.add_argument("export", help="Directory holding the finished export")
    command.add_argument("inbox", help="Mounted SMB publishing inbox")
    command.add_argument("stream", help="Build stream name, such as example-game-web")
    command.add_argument("version")
    for local in (False, True):
        command = commands.add_parser("build-local" if local else "build", help=(
            "Run a recipe and register its finished local export" if local else
            "Run a recipe and submit its finished export to SMB"))
        command.add_argument("--timeout", type=int, default=7200, help="Recipe time limit in seconds (default 7200)")
        if local:
            command.add_argument("--record", default=".basaltwater/publishing-complete.json")
            command.add_argument("repository")
        command.add_argument("export", help="Directory the recipe will write (relative to REPOSITORY for build-local)")
        if not local:
            command.add_argument("inbox", help="Mounted SMB publishing inbox")
            command.add_argument("stream")
        command.add_argument("version")
        command.add_argument("recipe", nargs="+", metavar="COMMAND")
    command = commands.add_parser("inbox-receive", help="Process completed submissions on their storage host")
    command.add_argument("incoming")
    command.add_argument("releases")
    command.add_argument("group")
    command.add_argument("--mount", required=True, help="Expected data disk mount, or / for root storage")
    command = commands.add_parser("prepare")
    command.add_argument("project")
    releases = command.add_mutually_exclusive_group()
    releases.add_argument("--tag", default="", help="Queue an import of a specific GitHub release tag")
    releases.add_argument("--latest", action="store_true", help="Queue the latest GitHub release on the saved track")
    command.add_argument("--asset", default="", help="Override the saved archive filename for --tag")
    command = commands.add_parser("upload")
    command.add_argument("artifact")
    command.add_argument("--wait", action="store_true")
    command.add_argument("--timeout", type=int, help="Caller wait limit in seconds (1–86400, default 600)")
    command = commands.add_parser("cancel")
    command.add_argument("run")
    commands.add_parser("worker", help="Process the durable queue (no schedule ownership)")
    command = commands.add_parser("schedule", help="Prepare completed builds for manual publication")
    command.add_argument("project")
    command.add_argument("--interval", type=int, default=60, help="Polling minutes; the running panel owns schedules")
    command.add_argument("--source", choices=("github", "completed"), default="", help="Choose GitHub or the completed local/shared build")
    command = commands.add_parser("job")
    command.add_argument("id")
    command.add_argument("action", choices=("pause", "resume", "remove", "edit"))
    command.add_argument("--interval", type=int, help="New polling minutes for edit only; does not resume or accept a new destination")
    command = commands.add_parser("draft", help="Import an unreviewed draft; imported approvals are rejected")
    command.add_argument("project")
    command.add_argument("file")
    command = commands.add_parser("export", help="Export exact human-reviewed text")
    command.add_argument("draft")
    command.add_argument("--handoff", action="store_true")
    command = commands.add_parser("remove-artifact")
    command.add_argument("artifact")
    command = commands.add_parser("promote-itch", help="Re-upload retained bytes to another configured channel")
    command.add_argument("artifact")
    command.add_argument("destination")
    command = commands.add_parser("release", help="Prepare a manual Steamworks BuildID handoff")
    command.add_argument("run")
    command.add_argument("--branch", default="default")
    command = commands.add_parser("beta-prepare", help="Observe a non-default Steam beta promotion")
    command.add_argument("run")
    command.add_argument("branch")
    command = commands.add_parser("beta-promote", help="Queue an explicitly prepared beta promotion")
    command.add_argument("release")
    command = commands.add_parser("auth", help="Native terminal recovery; provider dialogue uses stderr and the final receipt uses stdout")
    command.add_argument("action", choices=("login", "logout"))
    command.add_argument("provider", choices=PROVIDERS)
    command.add_argument("--username", default="")
    for command in commands.choices.values():
        command.add_argument("--json", action="store_true", default=argparse.SUPPRESS)


def _run_view(run: dict) -> dict:
    view = dict(run)
    native = view["state"]
    states = {"queued": "queued", "running": "running", "uploaded": "succeeded", "promoted": "succeeded",
              "operator-confirmed": "succeeded", "preflight-failed": "failed", "not-submitted": "failed",
              "processing-failed": "failed", "cancelled": "cancelled"}
    view["schedule_id"] = view.get("job") or None
    view["job"] = {"id": view["id"], "state": states.get(native, "unknown"), "native_state": native}
    if "exit_code" in view:
        view["child_exit_code"] = view["exit_code"]
    return view


def run_publishing_command(args: argparse.Namespace) -> int:
    _ensure_imports(*_LAZY_IMPORTS)
    http_exception = _lazy("http").HTTPException
    name = args.publish_command
    admitted = None
    preparation = None
    stage = "validate"
    try:
        publisher = Publishing()
        result: object = {"ok": True}
        if name == "runs" and getattr(args, "id", None):
            with publisher.store.transaction() as db:
                result = _run_view(publisher.store.get(db, "runs", args.id))
        elif name in {"status", "projects", "jobs", "runs"}:
            snapshot = publisher.status()
            snapshot["runs"] = [_run_view(run) for run in snapshot["runs"]]
            result = snapshot if name == "status" else {name: snapshot[name]}
        elif name == "project":
            result = publisher.save_project(args.id, args.repository, args.provider, args.target,
                                            depot=args.depot, username=args.username, record=args.record, hidden=args.hidden,
                                            build_root=args.build_root, github_repository=args.github_repository,
                                            github_private=args.github_private, github_asset=args.github_asset,
                                            archive_root=args.archive_root, github_prerelease=args.github_prerelease,
                                            github_unwrap=args.github_unwrap, github_storage=args.github_storage,
                                            github_workflow=args.github_workflow, extra_depots=args.extra_depots,
                                            github_depot_assets="\n".join(args.github_depot_asset) if args.github_depot_asset is not None else None)
        elif name == "complete":
            result = complete_record(args.repository, args.path, args.build_id, args.record)
        elif name == "archive-complete":
            result = complete_archive(args.directory, args.archive, args.build_id)
        elif name == "archive-transfer":
            stage = "archive_transfer"
            result = transfer_archive(args.source, args.destination, group=args.group)
        elif name == "submit":
            from lib.publishing.handoff import submit_export

            stage = "submit"
            result = submit_export(args.export, args.inbox, args.stream, args.version)
        elif name in {"build", "build-local"}:
            from lib.publishing.build_recipe import build_and_complete, build_and_submit

            if name == "build-local":
                result = build_and_complete(args.repository, args.export, args.version, args.recipe,
                                            record=args.record, timeout=args.timeout)
            else:
                result = build_and_submit(args.export, args.inbox, args.stream, args.version, args.recipe, timeout=args.timeout)
        elif name == "inbox-receive":
            from lib.publishing.handoff import receive_inbox

            stage = "receive"
            result = {"received": receive_inbox(args.incoming, args.releases, args.group, expected_mount=args.mount)}
        elif name == "prepare":
            if args.tag or args.asset or args.latest:
                from lib.publishing.preparation import queue_preparation

                preparation = queue_preparation(publisher, args.project, tag=args.tag, asset=args.asset, latest=args.latest)
                stage = "start_worker"
                publisher.start_worker(queue="preparation")
                result = {"preparation": preparation}
            else:
                result = publisher.prepare(args.project)
        elif name == "upload":
            timeout = args.timeout if args.timeout is not None else 600
            if args.timeout is not None and not args.wait or not 1 <= timeout <= 86400:
                raise ValueError("--timeout requires --wait and accepts 1–86400 seconds")
            result = _run_view(publisher.upload(args.artifact))
            admitted = result["job"]
            if admitted["state"] in {"queued", "running"}:
                stage = "start_worker"
                publisher.start_worker()
            if args.wait:
                stage = "wait"
                deadline = time.monotonic() + timeout
                while result["job"]["state"] in {"queued", "running"}:
                    with publisher.store.transaction() as db:
                        result = _run_view(publisher.store.get(db, "runs", admitted["id"]))
                    admitted = result["job"]
                    remaining = deadline - time.monotonic()
                    if admitted["state"] not in {"queued", "running"}:
                        break
                    if remaining <= 0:
                        return write_result(failure("wait_timeout", "Inspect the same publishing run after the caller wait expired",
                                                    **result, stage="wait", effect="unknown"))
                    time.sleep(min(0.5, remaining))
        elif name == "cancel":
            publisher.cancel(args.run)
            stage = "read_cancellation"
            with publisher.store.transaction() as db:
                result = _run_view(publisher.store.get(db, "runs", args.run))
            result["cancellation"] = "confirmed" if result["state"] == "cancelled" else "requested"
        elif name == "worker":
            work(publisher)
        elif name == "schedule":
            result = publisher.schedule(args.project, args.interval, source=args.source)
        elif name == "job":
            if args.action == "edit":
                if args.interval is None:
                    raise ValueError("Editing a schedule requires --interval")
                result = publisher.edit_schedule(args.id, args.interval)
            else:
                if args.interval is not None:
                    raise ValueError("--interval requires the edit action")
                publisher.job_action(args.id, args.action)
        elif name == "draft":
            value = read_json_file(args.file, max_bytes=128 * 1024)
            allowed = {"language", "title", "body", "source", "replaces", "release", "publish_at", "late_minutes"}
            if not isinstance(value, dict) or set(value) - allowed or not {"language", "title", "body"} <= set(value):
                raise ValueError("Draft accepts language, title, body, source, replaces, release, publish_at and late_minutes only")
            result = publisher.draft(args.project, **value)
        elif name == "export":
            result = publisher.export(args.draft, dispatch=args.handoff)
        elif name == "remove-artifact":
            publisher.remove_artifact(args.artifact)
        elif name == "promote-itch":
            result = _run_view(publisher.promote_itch(args.artifact, args.destination))
            admitted = result["job"]
            stage = "start_worker"
            publisher.start_worker()
        elif name == "release":
            result = publisher.create_release(args.run, args.branch)
        elif name == "beta-prepare":
            from lib.publishing.steam import prepare_beta

            result = prepare_beta(publisher, args.run, args.branch)
        elif name == "beta-promote":
            from lib.publishing.steam import queue_beta

            result = _run_view(queue_beta(publisher, args.release))
            admitted = result["job"]
            stage = "start_worker"
            publisher.start_worker()
        elif name == "auth":
            if os.geteuid() == 0 or not sys.stdin.isatty() or not sys.stdout.isatty():
                raise RuntimeError("Native authentication requires a human non-root terminal; use the HTTPS panel")
            if args.action == "logout":
                PublishingAuth(publisher).logout(args.provider)
            else:
                if args.provider == "steamcmd" and not validate_steam_account_name(args.username):
                    raise ValueError("Supply the Steam account name")
                with file_lock(private_directory(publisher.store.root) / (args.provider + ".lock")) as fd:
                    native = credential_paths(args.provider, publisher.home)
                    binary = executable(args.provider, publisher.home)
                    command = [binary, "-i", str(native), "login"] if args.provider == "butler" else [binary, "+login", args.username, "+quit"]
                    completed = subprocess.run(command, cwd=str(publisher.home), env=environment(publisher.home, login=True),
                                               stdout=sys.stderr, timeout=900, check=False, umask=0o077, pass_fds=(fd,))
                    session_saved = PublishingAuth(publisher).finish_login(args.provider, args.username or "", completed.returncode)
                result = {"ok": session_saved, "provider": args.provider,
                          "child_exit_code": completed.returncode}
        if name == "upload" and args.wait and result["job"]["state"] != "succeeded":
            effect = "unknown" if result["job"]["state"] == "unknown" else "none"
            return write_result(from_report({**result, "stage": "upload", "effect": effect}, ok=False,
                                            issue="upload_unconfirmed", error="Inspect the retained publication run before retrying"))
        if result.get("ok") is False:
            return write_result(from_report({**result, "stage": "authentication", "effect": "unknown"}, ok=False,
                                            issue="authentication_failed", error="The provider login did not succeed"))
        return write_result(success(**result))
    except BuildRecipeFailure as exc:
        fields = {"build_job": exc.job, "stage": exc.stage,
                  "effect": "unknown" if exc.stage == "completion" else "none"}
        if exc.exit_code is not None:
            fields["child_exit_code"] = exc.exit_code
        return write_result(failure(exc.issue, str(exc), **fields))
    except KeyboardInterrupt:
        if name not in {"build", "build-local"}:
            raise
        return write_result(failure("build_cancelled", "The build was interrupted.", stage="build", effect="unknown"))
    except (OSError, RuntimeError, ValueError, TypeError, subprocess.SubprocessError, http_exception) as exc:
        # Never print provider exceptions, credentials, or imported text here.
        issue = "invalid_input" if isinstance(exc, (ValueError, TypeError)) and stage == "validate" else "publishing_failed"
        fields = {}
        if name not in {"status", "projects", "jobs", "runs"}:
            fields.update(stage=stage if stage != "validate" else name.replace("-", "_"),
                          effect="applied" if (admitted or preparation) and stage == "start_worker" or stage == "read_cancellation"
                          else "none" if issue == "invalid_input" else "unknown")
        if admitted:
            fields["job"] = admitted
        if preparation:
            fields["preparation"] = preparation
        message = "Publishing action failed. Inspect the project, artifact and VM-local operation history"
        if isinstance(exc, ReleaseImportError):
            message = str(exc)
        elif name == "archive-transfer":
            message = "Could not transfer the ZIP. Check both directories, local storage space and permissions on the storage host."
        elif name == "submit":
            message = "Could not submit the build. Check the completed export, SMB mount and available disk space."
        elif name == "build":
            message = "Could not finish the build or handoff. Check the recipe, timeout, export and SMB mount."
        elif name == "build-local":
            message = "Could not finish the build or completion record. Check the recipe, timeout and export."
        return write_result(failure(issue, message, **fields))

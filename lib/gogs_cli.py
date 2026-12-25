"""Operator commands for basaltwater-managed Gogs services."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from lib.lazy_imports import lazy_names

if TYPE_CHECKING:
    from lib.types import JSONDict

__getattr__, _lazy = lazy_names(globals(), {
    "shlex": ("shlex", None),
    "urlsplit": ("urllib.parse", "urlsplit"),
    "load_setup_command": ("lib.cache", "load_setup_command"),
    "GogsClient": ("lib.gogs_client", "GogsClient"),
    "published_refs": ("lib.gogs_recovery", "published_refs"),
    "seed_repository": ("lib.gogs_recovery", "seed_repository"),
    "verify_repository": ("lib.gogs_recovery", "verify_repository"),
    "configure_github_gogs_repository": ("lib.gogs_repository", "configure_github_gogs_repository"),
    "validate_mirror_ref": ("lib.gogs_repository", "validate_mirror_ref"),
    "build_ssh_command": ("lib.ssh_utils", "build_ssh_command"),
    "ssh_batch_mode": ("lib.ssh_utils", "ssh_batch_mode"),
    "validate_host": ("lib.validators", "validate_host"),
    "validate_username": ("lib.validators", "validate_username"),
})


DEFAULT_MIN_FREE_BYTES = 1024 * 1024 * 1024
DEFAULT_MIN_FREE_INODES = 10_000
DEFAULT_MAX_UPDATE_AGE_SECONDS = 9 * 24 * 60 * 60


def add_gogs_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register Gogs operator commands."""
    parser = subparsers.add_parser(
        "gogs",
        help="Inspect Gogs or configure a local GitHub/Gogs repository",
    )
    commands = parser.add_subparsers(dest="gogs_command", help="Gogs command")
    health = commands.add_parser(
        "health",
        help="Check Gogs service, storage, SQLite, LFS, updates, and nginx",
    )
    health.add_argument("host", help="Remote Gogs host")
    health.add_argument("--username", "-u", help="SSH username")
    health.add_argument("--key", "-i", dest="ssh_key", help="SSH private key")
    health.add_argument("--json", action="store_true", help="Output stable JSON")
    health.add_argument(
        "--min-free-bytes",
        type=int,
        default=DEFAULT_MIN_FREE_BYTES,
        help="Fail below this many available bytes",
    )
    health.add_argument(
        "--min-free-inodes",
        type=int,
        default=DEFAULT_MIN_FREE_INODES,
        help="Fail below this many available inodes",
    )
    configure = commands.add_parser(
        "repo-configure",
        help="Use GitHub for code and Gogs for a Git mirror and all LFS objects",
    )
    configure.add_argument(
        "repository",
        nargs="?",
        default=".",
        help="Clean local Git worktree root (default: current directory)",
    )
    configure.add_argument(
        "--github-url",
        required=True,
        help="Canonical GitHub HTTPS repository URL",
    )
    configure.add_argument(
        "--gogs-url",
        required=True,
        help="Matching Gogs HTTPS repository URL",
    )
    configure.add_argument(
        "--mirror-remote",
        default="gogs",
        help="Gogs remote name (default: gogs)",
    )
    configure.add_argument(
        "--track",
        action="append",
        default=[],
        metavar="PATTERN",
        help="Add a Git LFS tracking pattern; repeatable",
    )
    configure.add_argument(
        "--no-combined-push",
        action="store_true",
        help="Do not make a push to origin also update the Gogs Git mirror",
    )
    configure.add_argument(
        "--dry-run",
        action="store_true",
        help="Show local changes and remote steps without contacting servers or reading secrets",
    )
    configure.add_argument(
        "--write-lfsconfig", action="store_true",
        help="Expose the LFS URL in .lfsconfig instead of keeping it in local Git config",
    )
    configure.add_argument("--ca-cert", metavar="PEM", help="Trusted Gogs CA or server PEM file")
    configure.add_argument("--username", help="Gogs login (default: repository owner)")
    configure.add_argument(
        "--keyring", action="store_true", help="Use and save a verified Gogs token with libsecret",
    )
    configure.add_argument(
        "--create-private", action="store_true",
        help="Create the authenticated user's private Gogs repository if missing",
    )
    configure.add_argument(
        "--seed", action="store_true", help="Copy missing published GitHub branches and tags to Gogs",
    )
    configure.add_argument(
        "--default-branch", metavar="BRANCH", help="Select an existing or seeded branch on Gogs",
    )
    secrets = configure.add_mutually_exclusive_group()
    secrets.add_argument("--token-stdin", action="store_true", help="Read the API token from a pipe")
    secrets.add_argument(
        "--password-stdin", action="store_true",
        help="Read the one-time web password from a pipe if the branch needs changing",
    )
    configure.add_argument(
        "--verify", action="store_true", help="Compare refs and restore Gogs assets after setup",
    )
    verify = commands.add_parser(
        "repo-verify", help="Compare published refs and test a fresh Gogs LFS checkout",
    )
    verify.add_argument("repository", nargs="?", default=".", help="Configured local worktree")
    verify.add_argument("--mirror-remote", default="gogs", help="Gogs remote name")
    verify.add_argument("--default-branch", help="Expected Gogs branch (default: GitHub HEAD)")
    for command in (configure, verify):
        command.add_argument("--json", action="store_true", help="Output one JSON result instead of text")


def _resolve_connection(
    host: str,
    username: str | None,
    ssh_key: str | None,
) -> tuple[str, str | None]:
    config = _lazy("load_setup_command")(host)
    if config:
        username = username or config.username
        ssh_key = ssh_key or config.ssh_key
    return username or "root", ssh_key


def _remote_health_script(min_free_bytes: int, min_free_inodes: int) -> str:
    """Return a root-side Python health probe with no external dependencies."""
    return f'''
import configparser, glob, json, os, re, subprocess, time, urllib.parse

STATE = "/opt/basaltwater/state/gogs.json"
UPDATE_STATE = "/opt/basaltwater/state/gogs_update.json"
MIN_FREE_BYTES = {min_free_bytes}
MIN_FREE_INODES = {min_free_inodes}
MAX_UPDATE_AGE_SECONDS = {DEFAULT_MAX_UPDATE_AGE_SECONDS}

def run(*args):
    return subprocess.run(args, check=False, capture_output=True, text=True, timeout=60)

def directory_size(path):
    if not os.path.exists(path):
        return 0
    result = run("du", "-sx", "-B1", "--", path)
    try:
        return int(result.stdout.split()[0]) if result.returncode == 0 else None
    except (IndexError, ValueError):
        return None

with open(STATE, encoding="utf-8") as source:
    state = json.load(source)
data_path = state["data_path"]
config_path = state["config_path"]

service = run("systemctl", "is-active", "gogs")
service_active = service.returncode == 0 and service.stdout.strip() == "active"

mount = run("findmnt", "-J", "-o", "SOURCE,FSTYPE,TARGET", "-T", data_path)
mount_value = {{}}
if mount.returncode == 0:
    try:
        filesystems = json.loads(mount.stdout).get("filesystems", [])
        if filesystems:
            mount_value = filesystems[0]
    except (ValueError, TypeError):
        pass

stats = os.statvfs(data_path)
free_bytes = stats.f_bavail * stats.f_frsize
free_inodes = stats.f_favail
paths = [
    data_path,
    data_path + "/data",
    data_path + "/data/lfs-objects",
    data_path + "/data/tmp/lfs-objects",
    data_path + "/repositories",
    data_path + "/log",
]
path_health = {{}}
lfs_temp_path = data_path + "/data/tmp/lfs-objects"
lfs_temp_access_path = lfs_temp_path
# Gogs removes staging directories at startup and recreates them on upload.
while not os.path.lexists(lfs_temp_access_path):
    parent = os.path.dirname(lfs_temp_access_path)
    if parent == lfs_temp_access_path:
        break
    lfs_temp_access_path = parent
for path in paths:
    access_path = lfs_temp_access_path if path == lfs_temp_path else path
    access = run(
        "runuser", "-u", "git", "--", "test",
        "-r", access_path, "-a", "-w", access_path, "-a", "-x", access_path,
    )
    path_health[path] = os.path.isdir(access_path) and access.returncode == 0

database_path = data_path + "/data/gogs.db"
sqlite_healthy = False
if os.path.isfile(database_path) and not os.path.islink(database_path):
    database = run(
        "sqlite3", "-readonly", database_path,
        "PRAGMA quick_check; SELECT COUNT(*) FROM sqlite_master "
        "WHERE type = 'table' AND name IN ('user', 'repository');",
    )
    sqlite_healthy = database.returncode == 0 and database.stdout.splitlines() == ["ok", "2"]

usage = {{
    "repositories": directory_size(data_path + "/repositories"),
    "lfs_objects": directory_size(data_path + "/data/lfs-objects"),
    "attachments": directory_size(data_path + "/data/attachments"),
    "logs": directory_size(data_path + "/log"),
}}

update = run(
    "systemctl", "show", "auto-update-gogs.service",
    "--property=ActiveState,Result,ExecMainStatus", "--no-pager",
)
update_state = {{}}
for line in update.stdout.splitlines():
    if "=" in line:
        key, value = line.split("=", 1)
        update_state[key] = value
update_failed = update_state.get("ActiveState") == "failed" or update_state.get("Result") not in (None, "", "success")
update_state["available"] = update.returncode == 0
timer = run(
    "systemctl", "show", "auto-update-gogs.timer",
    "--property=ActiveState,NextElapseUSecRealtime", "--no-pager",
)
timer_state = {{}}
for line in timer.stdout.splitlines():
    if "=" in line:
        key, value = line.split("=", 1)
        timer_state[key] = value
timer_state["available"] = timer.returncode == 0
timer_active = timer_state.get("ActiveState") == "active"
timer_scheduled = timer_state.get("NextElapseUSecRealtime") not in (None, "", "n/a")

update_check = {{}}
update_check_source = UPDATE_STATE if os.path.exists(UPDATE_STATE) else STATE
try:
    update_check_age_seconds = max(0, int(time.time() - os.path.getmtime(update_check_source)))
except OSError:
    update_check_age_seconds = None
if update_check_source == UPDATE_STATE:
    try:
        with open(UPDATE_STATE, encoding="utf-8") as source:
            update_check = json.load(source)
    except (OSError, ValueError, TypeError):
        update_check = {{}}
update_check_successful = (
    update_check.get("schema_version") == 1
    and update_check.get("successful") is True
    if update_check_source == UPDATE_STATE
    else True
)
update_check_stale = (
    update_check_age_seconds is None
    or update_check_age_seconds > MAX_UPDATE_AGE_SECONDS
)

app = configparser.ConfigParser(interpolation=None)
with open(config_path, encoding="utf-8") as source:
    app.read_string("[DEFAULT]\\n" + source.read())
external_url = app.get("server", "EXTERNAL_URL", fallback="")
remote_lfs_endpoint_configured = bool(external_url) and not bool(
    re.match(r"^https?://(?:127\\.0\\.0\\.1|localhost)(?::|/)", external_url)
)
nginx_required = external_url.startswith("https://")

nginx_limit_bytes = None
nginx_site_path = None
nginx_content = ""
for nginx_path in glob.glob("/etc/nginx/sites-enabled/gogs_*"):
    try:
        content = open(nginx_path, encoding="utf-8").read()
    except OSError:
        continue
    nginx_site_path = nginx_path
    nginx_content = content
    match = re.search(r"client_max_body_size\\s+(\\d+)([kKmMgG]?)\\s*;", content)
    if match:
        scale = {{"": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}}[match.group(2).lower()]
        nginx_limit_bytes = int(match.group(1)) * scale
        break

nginx_service = run("systemctl", "is-active", "nginx")
nginx_active = nginx_service.returncode == 0 and nginx_service.stdout.strip() == "active"
nginx_validation = run("nginx", "-t") if nginx_required else None
nginx_config_valid = not nginx_required or nginx_validation.returncode == 0
frontend_healthy = False
frontend_mode = "direct"
if not nginx_required:
    try:
        backend_port = app.getint("server", "HTTP_PORT")
    except (ValueError, configparser.Error):
        backend_port = 0
    if 1 <= backend_port <= 65535:
        frontend = run(
            "curl", "--fail", "--silent", "--output", "/dev/null",
            "--write-out", "%{{http_code}}",
            "--noproxy", "*", "--connect-timeout", "3", "--max-time", "5",
            f"http://127.0.0.1:{{backend_port}}/",
        )
        frontend_healthy = frontend.returncode == 0 and frontend.stdout.strip() == "200"
if nginx_required and nginx_active and nginx_config_valid and nginx_site_path:
    parsed_url = urllib.parse.urlsplit(external_url)
    hostname = parsed_url.hostname or ""
    public_port = parsed_url.port or 443
    if re.search(r"listen\\s+[^;]*ssl", nginx_content):
        frontend_mode = "tls"
        cert_match = re.search(r"ssl_certificate\\s+([^;]+);", nginx_content)
        cert_path = cert_match.group(1).strip() if cert_match else ""
        if hostname and cert_path:
            frontend = run(
                "curl", "--fail", "--silent", "--output", "/dev/null",
                "--noproxy", "*", "--connect-timeout", "3", "--max-time", "5",
                "--cacert", cert_path,
                "--resolve", f"{{hostname}}:{{public_port}}:127.0.0.1",
                external_url,
            )
            frontend_healthy = frontend.returncode == 0
    else:
        frontend_mode = "cloudflare-origin"
        frontend = run(
            "curl", "--fail", "--silent", "--output", "/dev/null",
            "--noproxy", "*", "--connect-timeout", "3", "--max-time", "5",
            "-H", f"Host: {{hostname}}", "http://127.0.0.1/",
        )
        frontend_healthy = bool(hostname) and frontend.returncode == 0

filesystem = str(mount_value.get("fstype", ""))
healthy = all((
    service_active,
    sqlite_healthy,
    all(path_health.values()),
    filesystem.lower() not in ("cifs", "smb3"),
    free_bytes >= MIN_FREE_BYTES,
    free_inodes >= MIN_FREE_INODES,
    not update_failed,
    update_state["available"],
    timer_active,
    timer_scheduled,
    update_check_successful,
    not update_check_stale,
    not nginx_required or nginx_active,
    nginx_config_valid,
    frontend_healthy,
    (not nginx_required and nginx_limit_bytes is None) or (nginx_limit_bytes is not None and nginx_limit_bytes >= 512 * 1024 * 1024),
))

print(json.dumps({{
    "healthy": healthy,
    "service_active": service_active,
    "release": {{"tag": state.get("tag_name"), "archive_sha256": state.get("archive_sha256")}},
    "storage": {{
        "data_path": data_path,
        "source": mount_value.get("source"),
        "filesystem": mount_value.get("fstype"),
        "mount_target": mount_value.get("target"),
        "free_bytes": free_bytes,
        "free_inodes": free_inodes,
        "min_free_bytes": MIN_FREE_BYTES,
        "min_free_inodes": MIN_FREE_INODES,
        "paths_healthy": path_health,
        "lfs_temp_access_path": lfs_temp_access_path,
        "usage_bytes": usage,
    }},
    "sqlite_healthy": sqlite_healthy,
    "update_job": {{"failed": update_failed, **update_state}},
    "update_timer": {{"active": timer_active, "scheduled": timer_scheduled, **timer_state}},
    "update_check": {{
        **update_check,
        "age_seconds": update_check_age_seconds,
        "max_age_seconds": MAX_UPDATE_AGE_SECONDS,
        "stale": update_check_stale,
        "successful": update_check_successful,
    }},
    "nginx_upload_limit_bytes": nginx_limit_bytes,
    "nginx": {{
        "required": nginx_required,
        "active": nginx_active,
        "config_valid": nginx_config_valid,
        "site_path": nginx_site_path,
    }},
    "frontend": {{"healthy": frontend_healthy, "mode": frontend_mode}},
    "external_url": external_url,
    "remote_lfs_endpoint_configured": remote_lfs_endpoint_configured,
}}, sort_keys=True))
'''


def inspect_remote_gogs(
    host: str,
    username: str | None,
    ssh_key: str | None,
    min_free_bytes: int,
    min_free_inodes: int,
) -> dict[str, Any]:
    """Run the Gogs probe over SSH and return its JSON result."""
    if not _lazy("validate_host")(host):
        raise ValueError(f"Invalid Gogs host: {host}")
    if min_free_bytes < 0 or min_free_inodes < 0:
        raise ValueError("Gogs capacity thresholds must be non-negative")
    username, ssh_key = _resolve_connection(host, username, ssh_key)
    if not _lazy("validate_username")(username):
        raise ValueError(f"Invalid username: {username}")
    script = _remote_health_script(min_free_bytes, min_free_inodes)
    interpreter = f"python3 -c {_lazy('shlex').quote(script)}"
    remote_command = interpreter if username == "root" else f"sudo -n {interpreter}"
    command = _lazy("build_ssh_command")(
        host,
        username,
        ssh_key,
        batch_mode=_lazy("ssh_batch_mode")(),
        remote_command=remote_command,
    )
    result = subprocess.run(command, check=False, capture_output=True, text=True, timeout=90)
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "remote probe failed"
        raise RuntimeError(f"Gogs health check failed: {detail}")
    try:
        value = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Gogs health check returned invalid JSON") from exc
    if not isinstance(value, dict):
        raise RuntimeError("Gogs health check returned an invalid result")
    return value


def _format_health(value: dict[str, Any], host: str) -> str:
    storage = value.get("storage", {})
    update = value.get("update_job", {})
    timer = value.get("update_timer", {})
    check = value.get("update_check", {})
    usage = storage.get("usage_bytes", {})
    lines = [
        f"Gogs health for {host}: {'healthy' if value.get('healthy') else 'UNHEALTHY'}",
        f"  Service: {'active' if value.get('service_active') else 'inactive'}",
        f"  SQLite: {'ok' if value.get('sqlite_healthy') else 'FAILED'}",
        f"  Storage: {storage.get('source')} ({storage.get('filesystem')}) at {storage.get('mount_target')}",
        f"  Free: {storage.get('free_bytes')} bytes, {storage.get('free_inodes')} inodes",
        "  Usage: " + ", ".join(f"{name}={size}" for name, size in usage.items()),
        f"  Update job: {'FAILED' if update.get('failed') else 'ok'}",
        f"  Update timer: {'active' if timer.get('active') and timer.get('scheduled') else 'FAILED'}",
        f"  Last update check: {'STALE' if check.get('stale') else 'ok'} ({check.get('age_seconds')} seconds ago)",
        f"  Nginx upload limit: {value.get('nginx_upload_limit_bytes')}",
        "  Nginx: "
        + (
            "not required"
            if not value.get("nginx", {}).get("required")
            else (
                "ok"
                if value.get("nginx", {}).get("active")
                and value.get("nginx", {}).get("config_valid")
                else "FAILED"
            )
        ),
        "  Public web endpoint: "
        + ("ok" if value.get("frontend", {}).get("healthy") else "FAILED"),
        "  Remote LFS endpoint: "
        + (
            "configured (network reachability not probed)"
            if value.get("remote_lfs_endpoint_configured")
            else "loopback-only"
        ),
    ]
    return "\n".join(lines)


def _configure(args: argparse.Namespace, result: JSONDict) -> None:
    auth = bool(args.keyring or args.create_private or args.seed or args.default_branch)
    if args.seed and os.environ.get("GIT_LFS_SKIP_PUSH"):
        raise ValueError("Unset GIT_LFS_SKIP_PUSH before seeding Gogs")
    if (args.username or args.token_stdin) and not auth:
        raise ValueError("Gogs credentials require a keyring or server setup step")
    if args.password_stdin and not args.default_branch:
        raise ValueError("--password-stdin requires --default-branch")
    if args.write_lfsconfig and auth:
        raise ValueError("Private repository setup requires clone-local LFS configuration")
    username = args.username or _lazy("urlsplit")(args.gogs_url).path.strip("/").split("/")[0]
    options = dict(
        mirror_remote=args.mirror_remote, track_patterns=args.track,
        combined_push=not args.no_combined_push, write_lfsconfig=args.write_lfsconfig,
        ca_cert=args.ca_cert, keyring_user=username if args.keyring else None,
    )
    configure_repo = _lazy("configure_github_gogs_repository")
    plan = configure_repo(
        args.repository, args.github_url, args.gogs_url, dry_run=True, **options,
    )
    root = Path(plan["repository"])
    client = _lazy("GogsClient")(plan["gogs_url"], username, plan["ca_cert"]) if auth else None
    if args.dry_run:
        result.update(plan)
        result["steps"] = [name for name, selected in (
            ("authenticate", auth), ("create_private" if args.create_private else "check_private", auth),
            ("keyring", args.keyring), ("configure", True), ("seed", args.seed),
            ("default_branch", args.default_branch), ("verify", args.verify),
        ) if selected]
        result["default_branch"] = args.default_branch
        return

    completed = result["completed"]
    if client:
        result["stage"] = "authenticate"
        save = client.authenticate(keyring=args.keyring, token_stdin=args.token_stdin)
        result["stage"] = "private_repository"
        if args.create_private:
            result["effect"] = "unknown"
        created = client.ensure_private(create=args.create_private)
        result["effect"] = "partial" if created else "none"
        result["created"] = created
        if created:
            completed.append("create_private")
        if save:
            result.update(stage="keyring", effect="unknown")
            client.store_token()
            completed.append("keyring")
    result.update(stage="configure", effect="unknown")
    # Revalidate the clean checkout after any interactive prompts or API calls.
    applied = configure_repo(
        str(root), plan["github_url"], plan["gogs_url"], **options,
    )
    completed.append("configure")
    result.update(repository=str(root), mirror_remote=args.mirror_remote, dry_run=False)
    if args.seed:
        result["stage"] = "seed"
        result["seeded_refs"] = _lazy("seed_repository")(
            root, args.mirror_remote, applied["gogs_url"], args.default_branch,
        )
        completed.append("seed")
    if client and args.default_branch:
        result.update(stage="default_branch", effect="partial")
        published_refs = _lazy("published_refs")
        refs = published_refs(root, args.mirror_remote)
        if f"refs/heads/{args.default_branch}" not in refs.refs:
            raise RuntimeError("Publish the selected Gogs branch before making it the default")
        if refs.default != args.default_branch or client.default_branch() != args.default_branch:
            result["effect"] = "unknown"
            client.set_default_branch(args.default_branch, password_stdin=args.password_stdin)
            if (
                published_refs(root, args.mirror_remote).default != args.default_branch
                or client.default_branch() != args.default_branch
            ):
                raise RuntimeError("Gogs HEAD and repository settings must agree on the default branch")
        result["default_branch"] = args.default_branch
        completed.append("default_branch")
    result["effect"] = "applied"


def _run_repository_command(args: argparse.Namespace) -> int:
    result: JSONDict = {
        "schema_version": 1, "ok": False, "stage": "preflight", "effect": "none", "completed": [],
    }
    try:
        if args.default_branch is not None:
            _lazy("validate_mirror_ref")(args.default_branch)
        configure = args.gogs_command == "repo-configure"
        if configure:
            _configure(args, result)
        if not configure or (args.verify and not args.dry_run):
            result["stage"] = "verify"
            result["verification"] = _lazy("verify_repository")(
                args.repository, args.mirror_remote, args.default_branch,
            )
            result["completed"].append("verify")
        result.update(ok=True, stage="complete")
        code = 0
    except (TimeoutError, subprocess.TimeoutExpired):
        result.update(issue="wait_timeout", error="Operation timed out. Inspect the current state before retrying")
        code = 124
    except ValueError as exc:
        result.update(issue="invalid_input", error=str(exc))
        code = 2
    except (RuntimeError, OSError) as exc:
        error = str(exc) if isinstance(exc, RuntimeError) else "Check local tools, files and connectivity"
        result.update(issue="unavailable", error=error)
        code = 1
    if args.json:
        print(json.dumps(result, sort_keys=True))
    elif code:
        print(f"Failed during {result['stage']} (effect {result['effect']}): {result['error']}", file=sys.stderr)
    elif result.get("dry_run"):
        print("Planned steps: " + ", ".join(result["steps"]))
        if result.get("default_branch"):
            print(f"Gogs default branch: {result['default_branch']}")
        for action in result["actions"]:
            print(f"  {action}")
    else:
        if configure:
            print(f"Configured {result['repository']} with mirror {result['mirror_remote']}")
            if args.track or args.write_lfsconfig:
                print("Review the worktree changes before committing. Tracking does not migrate history.")
        if "verification" in result:
            check = result["verification"]
            lfs = check["lfs"]
            print(f"Verified {check['branches']} branches and {check['tags']} tags")
            print(f"Restored {check['branch']} at {check['revision']}")
            print(f"Checked {lfs['paths']} LFS paths, {lfs['objects']} unique objects, {lfs['bytes']} bytes")
    return code


def run_gogs_command(args: argparse.Namespace) -> int:
    """Dispatch Gogs operator commands."""
    if args.gogs_command in {"repo-configure", "repo-verify"}:
        return _run_repository_command(args)
    if args.gogs_command != "health":
        print("Error: Gogs command required", file=sys.stderr)
        return 1
    try:
        value = inspect_remote_gogs(
            args.host,
            args.username,
            args.ssh_key,
            args.min_free_bytes,
            args.min_free_inodes,
        )
    except (ValueError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(value, indent=2, sort_keys=True) if args.json else _format_health(value, args.host))
    return 0 if value.get("healthy") is True else 1

#!/usr/bin/env python3
from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import ipaddress
import io
import json
import os
from pathlib import Path
import pwd
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
from typing import Optional, Callable
from urllib.parse import urlsplit

try:
    import argcomplete
except ImportError:
    argcomplete = None

from lib.agent_auth import OPENCODE_AUTH_ENVIRONMENT
from lib.agent_github import environment as github_environment
from lib.antigravity_auth_sources import (
    ANTIGRAVITY_AUTH_ENVIRONMENT,
    ANTIGRAVITY_AUTH_ENVIRONMENT_PREFIXES,
)
from lib.atomic_io import DEFAULT_JSON_MAX_BYTES, parse_json, read_regular_file, write_json_atomic
from lib.claude_auth_sources import CLAUDE_AUTH_ENVIRONMENT, CLAUDE_AUTH_SETTINGS
from lib.streamed_process import run_streamed
from lib.setup_prompts import PROMPT_RELAY_ENV, answer_setup_prompt
from lib.setup_payloads import PAYLOAD_NAMES, link_payloads, move_payloads, payload_workspace
from lib.agent_credentials import codex_auth_warning, inspect_codex_auth_file
from lib.config import DEFAULT_MACHINE_TYPE, SetupConfig, _normalize_nested_specs
from lib.credentials import prepare_runtime_config, store_cli_credentials
from lib.homebox_config import validate_homebox_settings
from lib.kiosk_config import validate_kiosk_settings
from lib.maintenance_defaults import DEFAULT_SETUP_TMPDIR
from lib.github_runner_config import PAYLOAD_NAME as RUNNER_PAYLOAD_NAME
from lib.github_api import github_git_url, run_github_git
from lib.github_runner_config import PROFILE as GITHUB_RUNNER_PROFILE
from lib.github_runner_credentials import prepare_registration_payload
from lib.network_transition import finish_network_transition
from lib.opencode_config import parse_opencode_config
from lib.proxmox_hosts import ProxmoxHost, find_proxmox_host, sync_proxmox_host
from lib.storage_routines import validate_configured_storage_specs
from lib.validators import validate_host, validate_username
from lib.validation import (
    validate_apt_packages,
    validate_agent_repositories,
    validate_agent_git_settings,
    validate_github_runner_settings,
    validate_git_author_email,
    validate_git_author_name,
    validate_browser_automation_settings,
    validate_antistatic_settings,
    validate_blender_profile,
    validate_deploy_specs,
    validate_deploy_git_url,
    validate_gogs_settings,
    validate_hosted_flags,
    validate_network_setup_settings,
    validate_rdp_settings,
    validate_samba_settings,
    validate_samba_share_credentials,
    validate_samba_share_specs,
    validate_smb_mount_specs,
    validate_web_interface_settings,
    validate_ssl_email,
    validate_memory_string,
    validate_filesystem_path,
    validate_timezone_name,
    validate_workspace_dir,
    validate_positive_integer,
)
from lib.cache import get_cache_path_for_host, save_setup_command
from lib.build_setup_state import BuildSetupRecoveryRequired, require_no_pending_build_setup
from lib.concurrency import ResourceBusyError, resource_lock
from lib.arg_parser import create_setup_argument_parser
from lib.display import print_setup_summary
from lib.interactive_setup import prompt_for_missing_passwords, run_interactive_setup
from lib.installation_info import write_setup_snapshot_metadata
from lib.notifications import validate_notification_args
from lib.proxmox_guest import resolve_guest_ssh_key
from lib.ssh_utils import (
    build_ssh_command,
    ensure_remote_sudo,
    get_ssh_control_path,
    ssh_batch_mode,
    ssh_process_timeout,
    workspace_pinned_ssh,
)
from lib.workspace import set_workspace_dir
from lib.runtime_source import ensure_source_directory, require_runtime_source
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REMOTE_SCRIPT_PATH = os.path.join(SCRIPT_DIR, "..", "remote_setup.py")
LIB_DIR = SCRIPT_DIR
CONFIG_DIR = os.path.join(SCRIPT_DIR, "..", "config")
SERVICE_TOOLS_DIR = os.path.join(SCRIPT_DIR, "..", "service_tools")
REMOTE_INSTALL_DIR = "/opt/basaltwater"
PERSISTENT_STATE_DIR = "/var/lib/basaltwater"
GIT_CACHE_DIR = os.path.expanduser("~/.cache/basaltwater/git_repos")

# Keep automatic maintenance inside the cache lock. The GC setting also covers
# Git versions that predate maintenance.autoDetach.
_GIT_FOREGROUND_OPTIONS = (
    "-c", "maintenance.autoDetach=false", "-c", "gc.autoDetach=false",
)
REMOTE_ARGS_FILENAME = ".remote_setup_args.json"
_TARGET_SETUP_LOCK_PATHS = (
    "/run/lock/basaltwater-setup-bootstrap.lock",
    "/run/lock/basaltwater-setup.lock",
)
# Run with isolated system Python before extracting or importing controller
# code. Shared sticky /run/lock protects the verified root-owned lock entries.
_REMOTE_STAGING_PREFLIGHT = """\
from __future__ import annotations
import os
import stat
import sys
from pathlib import Path

stage_parent = Path(sys.argv[1])
for path in (stage_parent, *stage_parent.parents):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        sys.exit(f"Unsafe runtime staging directory: {path}")
for path in sys.argv[2:]:
    fd = os.open(path, os.O_NOFOLLOW | os.O_CREAT | os.O_RDONLY | os.O_NONBLOCK, 0o600)
    info = os.fstat(fd)
    os.close(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        sys.exit(f"Unsafe setup lock: {path}")
"""
AGENT_PAYLOAD_DIRNAME = "agent_payload"
DEVICE_PAIRING_PAYLOAD_DIRNAME = "device_pairing_payload"
WEB_PANEL_PAYLOAD_DIRNAME = "web_panel_payload"
MAX_AGENT_CREDENTIAL_BYTES = 4 * 1024 * 1024
MAX_DEVICE_PAIRING_AUTH_BYTES = 64 * 1024
_GIT_IDENTITY_PAYLOAD_PATH = os.path.join("config", "git", "identity.json")
_LAST_REMOTE_ACCESS_DETAILS: dict[str, str] = {}
_REMOTE_ACCESS_PROGRESS_PREFIX = re.compile(r"^[✓ℹ]\s+")
_SYNCTHING_DEVICE_ID_PATTERN = re.compile(
    r"^[A-Z2-7]{7}(?:-[A-Z2-7]{7}){7}$"
)


def get_last_remote_access_details() -> dict[str, str]:
    """Return access details announced by the most recent remote setup."""

    return dict(_LAST_REMOTE_ACCESS_DETAILS)


def _record_remote_access_output(line: str) -> None:
    """Remember generated access details while preserving live setup output."""

    text = _REMOTE_ACCESS_PROGRESS_PREFIX.sub("", line.strip())
    url_prefixes = {
        "T3 Code HTTPS endpoint:": "t3code",
        "T3 Code pairing HTTPS endpoint:": "t3code-pairing",
        "Syncthing HTTPS admin:": "syncthing-admin",
    }
    for prefix, name in url_prefixes.items():
        if not text.startswith(prefix):
            continue
        url = text[len(prefix) :].strip()
        if re.fullmatch(r"https://[^\s]+", url):
            _LAST_REMOTE_ACCESS_DETAILS[name] = url
        return

    fingerprint_prefix = "Web panel CA SHA-256:"
    if text.startswith(fingerprint_prefix):
        fingerprint = text[len(fingerprint_prefix) :].strip()
        if re.fullmatch(r"[0-9a-f]{64}", fingerprint):
            _LAST_REMOTE_ACCESS_DETAILS["web-panel-ca-sha256"] = fingerprint
        return

    device_id_prefix = "Syncthing device ID:"
    if text.startswith(device_id_prefix):
        device_id = text[len(device_id_prefix) :].strip()
        if _SYNCTHING_DEVICE_ID_PATTERN.fullmatch(device_id):
            _LAST_REMOTE_ACCESS_DETAILS["syncthing-device-id"] = device_id


def _repository_cache_path(cache_dir: str, git_url: str, repo_name: str) -> str:
    """Return a cache path unique to the complete repository URL."""
    url_digest = hashlib.sha256(git_url.encode("utf-8")).hexdigest()[:16]
    return os.path.join(cache_dir, f"{repo_name}-{url_digest}")


def _checkout_repository_ref(repo_path: str, ref: str, url: str, *, shallow: bool = False) -> bool:
    """Fetch the exact requested namespace; never reuse a missing or stale ref."""
    depth = ["--depth", "1"] if shallow else []
    result = run_github_git(
        ["git", *_GIT_FOREGROUND_OPTIONS, "-C", repo_path, "fetch", *depth, "--no-tags", "origin",
         f"+{ref}:refs/basaltwater/deploy"],
        url, subprocess.run, remote="origin", probe_cwd=repo_path, capture_output=True, text=True, timeout=300,
    )
    if result.returncode:
        print(f"  Error selecting deployment ref {ref}: {result.stderr}")
        return False
    for command in (
        ["git", "-C", repo_path, "reset", "--hard", "refs/basaltwater/deploy"],
        ["git", "-C", repo_path, "clean", "-fdx"],
    ):
        result = subprocess.run(command, capture_output=True, text=True, timeout=300)
        if result.returncode != 0:
            print(f"  Error selecting deployment ref {ref}: {result.stderr}")
            return False
    return True


def _refresh_repository_cache(git_url: str, cache_path: str, repo_name: str) -> bool:
    """Create or refresh one cache while its caller owns the cache lock."""
    from lib.deploy_utils import parse_repository_source

    repository_url, ref = parse_repository_source(git_url)
    if not os.path.exists(cache_path):
        print(f"  Caching {git_url}...")
        os.makedirs(os.path.dirname(cache_path), exist_ok=True)
        result = run_github_git(
            ["git", "clone", *(["--no-checkout"] if ref else []), "--", repository_url, cache_path],
            repository_url, subprocess.run,
            capture_output=True,
            text=True,
            timeout=300,
        )
        if result.returncode != 0:
            print(f"  Error cloning repository: {result.stderr}")
            return False
        print(f"  ✓ Cached to {cache_path}")
        return _checkout_repository_ref(cache_path, ref, repository_url) if ref else True

    print(f"  Updating cached repository {repo_name}...")
    if ref:
        return _checkout_repository_ref(cache_path, ref, repository_url)
    result = run_github_git(
        ["git", *_GIT_FOREGROUND_OPTIONS, "-C", cache_path, "fetch", "origin" if github_git_url(repository_url) else "--all"],
        repository_url, subprocess.run, remote="origin", probe_cwd=cache_path,
        capture_output=True,
        text=True,
        timeout=300,
    )
    if result.returncode != 0:
        print(f"  Error fetching updates: {result.stderr}")
        return False

    # Fetch updates branch contents but leaves origin/HEAD pointing at the
    # cached default. Ask the remote again rather than replaying that old ref.
    result = run_github_git(
        ["git", "-C", cache_path, "remote", "set-head", "origin", "--auto"],
        repository_url, subprocess.run, remote="origin", probe_cwd=cache_path,
        capture_output=True,
        text=True,
        timeout=300,
    )
    if result.returncode != 0:
        print(f"  Error determining remote default branch: {result.stderr}")
        return False

    for command, label in (
        (["git", "-C", cache_path, "reset", "--hard", "refs/remotes/origin/HEAD"], "resetting"),
        (["git", "-C", cache_path, "clean", "-fdx"], "cleaning"),
    ):
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode != 0:
            print(f"  Error {label} repository: {result.stderr}")
            return False
    print("  ✓ Updated cached repository")
    return True


def _repository_checkout(repo_path: str) -> Optional[tuple[str, str]]:
    """Require a checked-out commit before accepting deployment source."""
    from lib.deploy_utils import get_git_commit_hash

    commit_hash = get_git_commit_hash(repo_path)
    if not commit_hash:
        print("  Error: repository has no checked-out HEAD commit; refusing deployment")
        return None
    return repo_path, commit_hash


def clone_repository(git_url: str, temp_dir: str, cache_dir: Optional[str] = None, dry_run: bool = False) -> Optional[tuple[str, str]]:
    from lib.deploy_utils import extract_repo_name, parse_repository_source, repository_stage_name

    try:
        validate_deploy_git_url(git_url)
        stage_name = repository_stage_name(git_url)
        repository_url, ref = parse_repository_source(git_url)
    except ValueError as exc:
        print(f"  Error: {exc}")
        return None
    repo_name = extract_repo_name(git_url)
    
    clone_path = os.path.join(temp_dir, stage_name)

    # A deployment dry run still needs real source files to validate basaltwater.json
    # and project support. Clone only into the disposable setup staging tree;
    # do not update or populate the persistent cache.
    if dry_run:
        print(f"  [DRY RUN] Cloning {git_url} for deployment preflight...")
        try:
            result = run_github_git(
                ["git", "clone", "--depth", "1", *(["--no-checkout"] if ref else []), "--", repository_url, clone_path],
                repository_url, subprocess.run, capture_output=True,
                text=True,
                timeout=300,
            )
            if result.returncode != 0:
                print(f"  Error cloning repository for preflight: {result.stderr}")
                return None
            if ref and not _checkout_repository_ref(clone_path, ref, repository_url, shallow=True):
                return None
            return _repository_checkout(clone_path)
        except Exception as exc:
            print(f"  Error cloning repository for preflight: {exc}")
            return None
    
    if cache_dir:
        cache_path = _repository_cache_path(cache_dir, git_url, repo_name)
        try:
            with resource_lock("git-cache", cache_path, wait=True):
                if not _refresh_repository_cache(git_url, cache_path, repo_name):
                    return None
                if os.path.exists(clone_path):
                    shutil.rmtree(clone_path)
                # Use Git's transfer protocol instead of walking .git/objects:
                # existing maintenance can repack/delete files during a copy.
                # --no-local also avoids hardlinks or an alternate object store,
                # so the staged repository survives later cache maintenance.
                for command, label in (
                    (["git", *_GIT_FOREGROUND_OPTIONS, "clone", "--no-local", "--", cache_path, clone_path],
                     "cloning cached repository"),
                    (["git", "-C", clone_path, "remote", "set-url", "origin", repository_url],
                     "restoring repository origin"),
                ):
                    result = subprocess.run(command, capture_output=True, text=True, timeout=300)
                    if result.returncode != 0:
                        print(f"  Error {label}: {result.stderr}")
                        return None
            print(f"  ✓ Staged to {clone_path}")
            return _repository_checkout(clone_path)
        except Exception as exc:
            print(f"  Error preparing repository cache: {exc}")
            return None
    else:
        print(f"  Cloning {git_url}...")
        try:
            result = run_github_git(
                ["git", "clone", *(["--no-checkout"] if ref else []), "--", repository_url, clone_path],
                repository_url, subprocess.run, capture_output=True,
                text=True,
                timeout=300
            )
            if result.returncode != 0:
                print(f"  Error cloning repository: {result.stderr}")
                return None
            print(f"  ✓ Cloned to {clone_path}")
            if ref and not _checkout_repository_ref(clone_path, ref, repository_url):
                return None
            
            return _repository_checkout(clone_path)
        except Exception as e:
            print(f"  Error cloning repository: {e}")
            return None


def copy_project_files(dest_dir: str) -> None:
    """Stage runtime code with permissions suitable for root-owned services."""
    validate_filesystem_path(dest_dir)
    project_root = os.path.normpath(os.path.join(SCRIPT_DIR, ".."))
    ignore_noise = shutil.ignore_patterns('__pycache__', '*.pyc', '.git')

    def reject_links(directory: str, names: list[str]) -> set[str]:
        ignored = ignore_noise(directory, names)
        for name in names:
            if name in ignored:
                continue
            path = os.path.join(directory, name)
            mode = os.lstat(path).st_mode
            if stat.S_ISLNK(mode):
                raise ValueError(f"Refusing symlinked runtime source: {path}")
            if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                raise ValueError(f"Runtime source must be a regular file or directory: {path}")
        return ignored

    items_to_copy = [
        "basaltwater.py",
        "remote_setup.py",
        "lib",
        "plugins",
        "game",
        "desktop",
        "web",
        "smb",
        "security",
        "sync",
        "common",
        "deploy",
    ]
    
    for item in items_to_copy:
        src = os.path.join(project_root, item)
        dst = os.path.join(dest_dir, item)
        if os.path.lexists(src):
            if os.path.islink(src):
                raise ValueError(f"Refusing symlinked runtime source: {src}")
            if os.path.isdir(src):
                shutil.copytree(src, dst, symlinks=True, ignore=reject_links)
            elif os.path.isfile(src):
                shutil.copy2(src, dst)
            else:
                raise ValueError(f"Runtime source must be a regular file or directory: {src}")
    # A shared controller checkout can be group-writable. Those modes must not
    # cross into the privileged runtime. Payloads are staged separately later.
    for directory, directories, files in os.walk(dest_dir):
        for name in directories:
            path = os.path.join(directory, name)
            if os.path.islink(path):
                raise ValueError(f"Refusing symlinked runtime source: {path}")
            os.chmod(path, 0o755)
        for name in files:
            path = os.path.join(directory, name)
            if os.path.islink(path):
                raise ValueError(f"Refusing symlinked runtime source: {path}")
            os.chmod(path, 0o755 if os.stat(path).st_mode & 0o111 else 0o644)
    write_setup_snapshot_metadata(project_root, dest_dir)


def _is_managed_local_install(install_dir: str) -> bool:
    """Return whether local setup would otherwise overwrite its managed source tree."""
    project_root = os.path.normpath(os.path.join(SCRIPT_DIR, ".."))
    try:
        return os.path.samefile(project_root, install_dir) and os.path.isdir(
            os.path.join(install_dir, ".git")
        )
    except FileNotFoundError:
        return False


def _runtime_state_path() -> str:
    """Return the durable state link exposed inside the runtime tree."""
    return os.path.join(REMOTE_INSTALL_DIR, "state")


def _ensure_local_runtime_state(*, inspect_runtime: bool) -> None:
    """Prepare durable state, refusing retired runtime-relative directories."""
    runtime_state = _runtime_state_path()
    if inspect_runtime and os.path.lexists(runtime_state) and not (
        os.path.islink(runtime_state)
        and os.readlink(runtime_state) == PERSISTENT_STATE_DIR
    ):
        raise RuntimeError(
            f"Retired runtime-relative state at {runtime_state}; use the intermediate "
            "version in docs/migration-guide.md before replacing this installation"
        )
    state = Path(PERSISTENT_STATE_DIR)
    ensure_source_directory(state, mode=0o700)
    # An execute-only ACL mask lets Syncthing traverse this otherwise private
    # directory. Leave it in place even if source activation later fails.
    if stat.S_IMODE(state.stat().st_mode) not in {0o700, 0o710}:
        state.chmod(0o700)


def _install_local_runtime_state_link() -> None:
    """Expose durable state without deleting unexpected runtime entries."""
    legacy_state_dir = _runtime_state_path()
    if os.path.lexists(legacy_state_dir):
        if (
            os.path.islink(legacy_state_dir)
            and os.readlink(legacy_state_dir) == PERSISTENT_STATE_DIR
        ):
            return
        raise RuntimeError(f"Refusing unexpected runtime state path: {legacy_state_dir}")
    os.symlink(PERSISTENT_STATE_DIR, legacy_state_dir, target_is_directory=True)


def _activate_local_runtime(build_dir: str) -> None:
    """Stage local setup payloads without destroying a managed Git worktree."""
    if os.path.lexists(os.path.join(os.path.dirname(REMOTE_INSTALL_DIR), "infra_tools")):
        raise RuntimeError(
            "infra-tools runtime migration is retired; use the intermediate version "
            "in docs/migration-guide.md before replacing this installation"
        )
    if os.path.islink(REMOTE_INSTALL_DIR):
        raise RuntimeError(f"Refusing symlinked runtime directory: {REMOTE_INSTALL_DIR}")
    runtime = Path(REMOTE_INSTALL_DIR)
    ensure_source_directory(runtime.parent, mode=0o755)
    trusted_previous = True
    if runtime.exists():
        try:
            require_runtime_source(runtime)
        except ValueError:
            trusted_previous = False
    _ensure_local_runtime_state(inspect_runtime=trusted_previous)
    if not trusted_previous or not _is_managed_local_install(REMOTE_INSTALL_DIR):
        parent_dir = os.path.dirname(REMOTE_INSTALL_DIR)
        stage_dir = tempfile.mkdtemp(prefix=".basaltwater-stage-", dir=parent_dir)
        backup_dir: Optional[str] = None
        quarantine_dir: Optional[str] = None
        activation_started = False
        try:
            shutil.copytree(build_dir, stage_dir, dirs_exist_ok=True, symlinks=True)
            os.chmod(stage_dir, 0o755)
            require_runtime_source(Path(stage_dir))
            if os.path.lexists(REMOTE_INSTALL_DIR):
                if trusted_previous:
                    backup_dir = tempfile.mkdtemp(
                        prefix=".basaltwater-previous-", dir=parent_dir,
                    )
                    os.rmdir(backup_dir)
                else:
                    quarantine_dir = tempfile.mkdtemp(
                        prefix=".basaltwater-quarantine-", dir=parent_dir,
                    )
                    backup_dir = os.path.join(quarantine_dir, "source")
            try:
                if backup_dir:
                    os.rename(REMOTE_INSTALL_DIR, backup_dir)
                activation_started = True
                os.rename(stage_dir, REMOTE_INSTALL_DIR)
                stage_dir = ""
                _install_local_runtime_state_link()
            except BaseException:
                try:
                    if activation_started and os.path.lexists(REMOTE_INSTALL_DIR):
                        shutil.rmtree(REMOTE_INSTALL_DIR)
                    if trusted_previous and backup_dir and os.path.lexists(backup_dir):
                        os.rename(backup_dir, REMOTE_INSTALL_DIR)
                        backup_dir = None
                except OSError as exc:
                    raise RuntimeError(
                        f"Runtime recovery is incomplete at {REMOTE_INSTALL_DIR}; "
                        f"recovery backup: {backup_dir or 'none (new installation)'}: {exc}"
                    ) from exc
                raise
            if backup_dir and trusted_previous:
                try:
                    shutil.rmtree(backup_dir)
                except OSError as exc:
                    print(f"  ⚠ Previous runtime cleanup failed at {backup_dir}: {exc}")
        finally:
            if quarantine_dir:
                if backup_dir and os.path.lexists(backup_dir):
                    print(f"  ⚠ Writable legacy runtime quarantined at {backup_dir}")
                else:
                    try:
                        os.rmdir(quarantine_dir)
                    except OSError as exc:
                        print(f"  ⚠ Empty quarantine cleanup failed at {quarantine_dir}: {exc}")
            if stage_dir and os.path.exists(stage_dir):
                shutil.rmtree(stage_dir)
        return

    managed_items = (
        "deployments",
        AGENT_PAYLOAD_DIRNAME,
        DEVICE_PAIRING_PAYLOAD_DIRNAME,
        WEB_PANEL_PAYLOAD_DIRNAME,
        RUNNER_PAYLOAD_NAME,
        REMOTE_ARGS_FILENAME,
    )
    parent_dir = os.path.dirname(REMOTE_INSTALL_DIR)
    stage_dir = tempfile.mkdtemp(prefix=".basaltwater-managed-stage-", dir=parent_dir)
    backup_dir = ""
    replaced: list[tuple[str, bool]] = []
    rollback_errors: list[str] = []
    cleanup_backup = False
    try:
        backup_dir = tempfile.mkdtemp(prefix=".basaltwater-managed-previous-", dir=parent_dir)
        for item in managed_items:
            source = os.path.join(build_dir, item)
            candidate = os.path.join(stage_dir, item)
            if os.path.isdir(source) and not os.path.islink(source):
                shutil.copytree(source, candidate, symlinks=True)
            elif os.path.isfile(source) and not os.path.islink(source):
                shutil.copy2(source, candidate)
            elif os.path.lexists(source):
                raise RuntimeError(f"Refusing unexpected managed payload: {source}")

        _install_local_runtime_state_link()
        os.chmod(REMOTE_INSTALL_DIR, 0o755)
        for item in managed_items:
            destination = os.path.join(REMOTE_INSTALL_DIR, item)
            previous = os.path.join(backup_dir, item)
            candidate = os.path.join(stage_dir, item)
            had_previous = os.path.lexists(destination)
            # Record intent before rename: an interruption can arrive just after
            # the filesystem changes but before Python records its return.
            replaced.append((item, had_previous))
            if had_previous:
                os.rename(destination, previous)
            if os.path.lexists(candidate):
                os.rename(candidate, destination)
        cleanup_backup = True
    except BaseException:
        cleanup_backup = False
        for item, had_previous in reversed(replaced):
            destination = os.path.join(REMOTE_INSTALL_DIR, item)
            previous = os.path.join(backup_dir, item)
            try:
                if had_previous and not os.path.lexists(previous):
                    continue
                if os.path.isdir(destination) and not os.path.islink(destination):
                    shutil.rmtree(destination)
                elif os.path.lexists(destination):
                    os.unlink(destination)
                if had_previous:
                    os.rename(previous, destination)
            except OSError as exc:
                rollback_errors.append(f"{item}: {exc}")
        if rollback_errors:
            raise RuntimeError(
                f"Managed runtime payload recovery is incomplete; backups at {backup_dir}: "
                + "; ".join(rollback_errors)
            )
        cleanup_backup = True
        raise
    finally:
        try:
            shutil.rmtree(stage_dir)
        except OSError as exc:
            print(f"  ⚠ Managed payload staging cleanup failed at {stage_dir}: {exc}")
        if backup_dir and cleanup_backup:
            try:
                shutil.rmtree(backup_dir)
            except OSError as exc:
                print(f"  ⚠ Previous managed payload cleanup failed at {backup_dir}: {exc}")
        elif backup_dir:
            print(f"  ⚠ Managed runtime recovery backups retained at {backup_dir}")


def prepare_deployments(config: SetupConfig, target_dir: str) -> None:
    if config.artifact_deployments or not config.deploy_specs:
        return
        
    print(f"\n{'='*60}")
    print("Cloning repositories locally...")
    print(f"{'='*60}")
    
    staged_urls: set[str] = set()
    manifests = {}
    for position, (_deploy_spec, git_url) in enumerate(config.deploy_specs, 1):
        if git_url in staged_urls:
            continue
        result = clone_repository(git_url, target_dir, cache_dir=GIT_CACHE_DIR, dry_run=config.dry_run)
        if result is None:
            raise RuntimeError(
                f"Failed to stage repository {position}; no target changes were started"
            )
        clone_path, commit_hash = result
        staged_urls.add(git_url)
        from lib.deploy_utils import detect_project_type, is_ruby_project, validate_repository_source_tree
        from lib.project_manifest import load_manifest

        validate_repository_source_tree(clone_path)
        if is_ruby_project(clone_path):
            raise RuntimeError(
                f"Ruby/Rails repository {git_url} cannot be deployed: "
                "Ruby/Rails deployments are no longer supported by Basaltwater."
            )
        manifest = load_manifest(clone_path)
        manifests[git_url] = manifest
        if manifest is not None and not manifest.components:
            raise RuntimeError('This manifest contains CI workflows only; there are no deployment components')
        if manifest is None and detect_project_type(clone_path) == "node":
            raise RuntimeError(
                f"Automatic Node deployment of {git_url} is no longer supported; "
                "declare build commands and output in basaltwater.json"
            )
        if manifest is not None:
            print(
                f"  ✓ Validated basaltwater.json ({len(manifest.components)} component(s))"
            )
        if commit_hash and not config.dry_run:
            repo_name = os.path.basename(clone_path)
            commit_file = os.path.join(target_dir, f"{repo_name}.commit")
            with open(commit_file, 'w') as f:
                f.write(commit_hash)

    from lib.deploy_utils import public_udp_enabled
    from lib.project_manifest import collect_public_udp, resolve_public_udp

    collect_public_udp([
        (destination.strip(), resolve_public_udp(manifests[git_url], public_udp_enabled(git_url)))
        for specs, git_url in config.deploy_specs
        for destination in specs.split(",") if destination.strip()
    ])


def _local_user_home() -> str:
    sudo_user = os.environ.get("SUDO_USER")
    if sudo_user and sudo_user != "root":
        try:
            return pwd.getpwnam(sudo_user).pw_dir
        except KeyError:
            pass
    return os.path.expanduser("~")


def _copy_existing_path(
    source: str, destination: str, *, exclude: tuple[str, ...] = (), skip_managed_skills: bool = False,
) -> bool:
    if not os.path.lexists(source):
        return False
    if os.path.islink(source):
        raise ValueError(f"Refusing to stage symlinked source path: {source}")

    os.makedirs(os.path.dirname(destination), exist_ok=True)
    if os.path.isdir(source):
        def reject_symlinks(directory: str, names: list[str]) -> list[str]:
            ignored = shutil.ignore_patterns(*exclude)(directory, names)
            for name in names:
                if name in ignored:
                    continue
                path = os.path.join(directory, name)
                if os.path.islink(path):
                    raise ValueError(
                        f"Refusing to stage symlinked source path: {path}"
                    )
                if skip_managed_skills and _managed_agent_skill(path, directory == source):
                    ignored.add(name)
            return list(ignored)

        shutil.copytree(
            source,
            destination,
            symlinks=False,
            ignore=reject_symlinks,
            dirs_exist_ok=True,
        )
    elif os.path.isfile(source):
        shutil.copy2(source, destination)
    else:
        raise ValueError(f"Source path must be a regular file or directory: {source}")
    return True


_AGENT_AUTH_FILENAMES = {
    "codex": "auth.json",
    "claude": ".credentials.json",
    "opencode": "auth.json",
}


def _credential_source_path(path: str, label: str) -> str:
    expanded = os.path.abspath(os.path.expanduser(path))
    validate_filesystem_path(expanded, must_exist=True)
    if os.path.islink(expanded) or not os.path.isfile(expanded):
        raise ValueError(f"{label} must be a regular, non-symlink file: {path}")
    mode = stat.S_IMODE(os.stat(expanded, follow_symlinks=False).st_mode)
    if mode & 0o022:
        raise ValueError(f"{label} must not be group- or world-writable: {path}")
    if os.path.getsize(expanded) > MAX_AGENT_CREDENTIAL_BYTES:
        raise ValueError(f"{label} exceeds the size limit: {path}")
    return expanded


def _stage_secret_file(source: str, destination: str, label: str) -> None:
    source_path = _credential_source_path(source, label)
    if not _copy_existing_path(source_path, destination):
        raise ValueError(f"{label} could not be read: {source}")
    os.chmod(destination, 0o600)
    print(f"  Staged {label}")


def _warn_for_codex_auth_source(source: str) -> None:
    metadata = inspect_codex_auth_file(source)
    if metadata.get("auth_mode") == "chatgpt":
        print(
            "  Note: Codex ChatGPT auth is renewable per-machine state; "
            "use a dedicated source for each VM"
        )
    warning = codex_auth_warning(metadata)
    if warning:
        print(f"  Warning: staged source: {warning}")


def _validate_htpasswd_content(content: bytes, label: str) -> None:
    """Validate the narrow Nginx password-file format accepted by portals."""

    if not content or len(content) > MAX_DEVICE_PAIRING_AUTH_BYTES:
        raise ValueError(f"{label} htpasswd file is empty or too large")
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{label} htpasswd file must be UTF-8 text") from exc
    records = [line for line in text.splitlines() if line]
    if not records:
        raise ValueError(f"{label} htpasswd file has no user records")
    for line in records:
        if any(ord(character) < 32 or ord(character) == 127 for character in line):
            raise ValueError(f"{label} htpasswd records contain control characters")
        username, separator, password_hash = line.partition(":")
        if not separator or not validate_username(username):
            raise ValueError(f"Invalid {label.lower()} htpasswd username: {username}")
        if not password_hash.startswith("$"):
            raise ValueError(
                f"{label} htpasswd entries must use crypt-style hashes"
            )


def _generated_htpasswd(username: str | None, password: str | None, label: str) -> bytes:
    if not username or not password:
        raise ValueError(f"{label} credentials are incomplete")
    try:
        result = subprocess.run(
            ["openssl", "passwd", "-6", "-stdin"],
            input=f"{password}\n",
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(
            f"OpenSSL is required to generate the {label.lower()} password file"
        ) from exc
    password_hash = result.stdout.strip()
    if result.returncode != 0 or not password_hash.startswith("$6$"):
        raise ValueError(f"OpenSSL could not generate the {label.lower()} password hash")
    payload = f"{username}:{password_hash}\n".encode("utf-8")
    _validate_htpasswd_content(payload, label)
    return payload


def prepare_device_pairing_payload(config: SetupConfig, payload_dir: str) -> None:
    """Stage a controller-local Basic Auth file without persisting its secret."""

    if not config.device_pairing_providers:
        return
    if not (
        config.device_pairing_auth_file
        or config.device_pairing_auth_username
        or config.device_pairing_auth_password
    ):
        return
    if config.dry_run:
        print("  [DRY RUN] Would stage device-pairing Basic Auth credentials")
        return

    if config.device_pairing_auth_file:
        source = _credential_source_path(
            config.device_pairing_auth_file,
            "Device-pairing htpasswd file",
        )
        if os.path.getsize(source) > MAX_DEVICE_PAIRING_AUTH_BYTES:
            raise ValueError("Device-pairing htpasswd file exceeds the size limit")
        with open(source, "rb") as file_obj:
            payload = file_obj.read()
    else:
        payload = _generated_htpasswd(
            config.device_pairing_auth_username,
            config.device_pairing_auth_password,
            "Device-pairing",
        )
    _validate_htpasswd_content(payload, "Device-pairing")
    destination = os.path.join(payload_dir, "htpasswd")
    _copy_existing_path_value(payload, destination)
    print("  Staged device-pairing Basic Auth credentials")


def prepare_web_panel_payload(config: SetupConfig, payload_dir: str) -> None:
    """Hash and stage the transient web panel password."""

    if config.web_panel_port is None or config.web_panel_auth_password is None:
        return
    if config.dry_run:
        print("  [DRY RUN] Would stage web panel Basic Auth credentials")
        return
    payload = _generated_htpasswd(
        config.username,
        config.web_panel_auth_password,
        "Web panel",
    )
    destination = os.path.join(payload_dir, "htpasswd")
    _copy_existing_path_value(payload, destination)
    print("  Staged web panel Basic Auth credentials")


def _github_host_entry(hosts_path: str, host: str) -> str:
    source = _credential_source_path(hosts_path, "GitHub CLI hosts file")
    with open(source, encoding="utf-8") as file_obj:
        lines = file_obj.readlines()
    entry = _github_host_entry_from_lines(lines, host)
    if entry is None:
        raise ValueError(f"GitHub CLI hosts file has no entry for {host}: {hosts_path}")
    return entry


def _github_host_entry_from_lines(lines: list[str], host: str) -> Optional[str]:
    start = None
    for index, line in enumerate(lines):
        if line.startswith(f"{host}:") or line.startswith(f"'{host}':") or line.startswith(f'"{host}":'):
            start = index
            break
    if start is None:
        return None
    end = len(lines)
    for index in range(start + 1, len(lines)):
        if lines[index].strip() and not lines[index][0].isspace() and not lines[index].lstrip().startswith("#"):
            end = index
            break
    return "".join(lines[start:end])


def _github_entry_has_token(entry: str) -> bool:
    """Return whether the retained host settings include a usable token value."""
    for line in entry.splitlines():
        stripped = line.strip()
        if not stripped.startswith("oauth_token:"):
            continue
        value = stripped.partition(":")[2].strip()
        return value not in {"", "null", "~", "''", '""'}
    return False


def _github_active_host_settings(entry: str) -> str:
    """Keep host-level settings only, leaving any inactive account credentials behind."""
    header, *lines = entry.splitlines(keepends=True)
    fields = [line for line in lines if line.strip() and not line.lstrip().startswith("#")]
    depth = min((len(line) - len(line.lstrip()) for line in fields), default=4)
    prefix = " " * depth
    selected = [line for line in fields if line.startswith(prefix)
                and line[depth:].startswith(("user:", "git_protocol:", "oauth_token:"))]
    # A hosts entry must be a mapping before we can append a token to it.
    host_header = header.rstrip("\r\n").partition(":")[0] + ":\n"
    return host_header + "".join(selected)


def _require_portable_github_auth(entry: str, diagnostic: str = "") -> None:
    if (re.search(r"(?m)^\s*(?:refreshable_oauth_token|'refreshable_oauth_token'|\"refreshable_oauth_token\")\s*:", entry)
            or "as a result of an expected refresh" in diagnostic):
        raise ValueError("This GitHub CLI login uses expiring credentials. Sign in directly on the target VM or seed its own "
                         "token with --git-auth-credential or --git-auth-file.")


def _github_token_entry(token: str, host: str) -> str:
    normalized = token.strip()
    if not normalized or any(character.isspace() for character in normalized):
        raise ValueError("GitHub token must be a non-empty single-line value")
    return f"{host}:\n    oauth_token: {json.dumps(normalized)}\n    git_protocol: https\n"


def _github_entry_with_token(entry: Optional[str], token: str, host: str) -> str:
    """Add a retrieved token without discarding host identity metadata."""
    if entry is None:
        return _github_token_entry(token, host)

    normalized = token.strip()
    if not normalized or any(character.isspace() for character in normalized):
        raise ValueError("GitHub token must be a non-empty single-line value")
    header, *fields = entry.splitlines(keepends=True)
    indentation = fields[0][:len(fields[0]) - len(fields[0].lstrip())] if fields else "    "
    token_line = f"{indentation}oauth_token: {json.dumps(normalized)}\n"
    return header + token_line + "".join(line for line in fields if not line.lstrip().startswith("oauth_token:"))


def _github_auth_payload_from_file(source: str, host: str) -> bytes:
    """Read a selected GitHub hosts entry or a one-line token file."""
    try:
        entry = _github_host_entry(source, host)
    except ValueError as hosts_error:
        source_path = _credential_source_path(source, "GitHub token file")
        with open(source_path, encoding="utf-8") as file_obj:
            token = file_obj.read().strip()
        if not token or any(character.isspace() for character in token):
            raise hosts_error
        entry = _github_token_entry(token, host)
    else:
        _require_portable_github_auth(entry)
        entry = _github_active_host_settings(entry)
        if not _github_entry_has_token(entry):
            raise ValueError(f"GitHub CLI hosts entry for {host} has no active oauth_token. Use a one-line token file instead.")
    return entry.encode("utf-8")


def _github_auth_payload_from_active(hosts_path: str, host: str) -> bytes:
    """Read active GitHub auth, including tokens held by gh's keyring."""
    hosts_file = Path(hosts_path).expanduser().absolute()
    original = ""
    entry: Optional[str] = None
    if os.path.lexists(hosts_file):
        original = _github_host_entry_from_validated_path(str(hosts_file), host) or ""
        if original:
            entry = _github_active_host_settings(original)
            if _github_entry_has_token(entry):
                _require_portable_github_auth(original)
                return entry.encode("utf-8")

    if os.geteuid() == 0 and os.environ.get("SUDO_USER") not in {None, "", "root"}:
        _require_portable_github_auth(original)
        raise ValueError("Read the active GitHub CLI login as the controller user without sudo, or seed the VM with "
                         "--git-auth-credential or --git-auth-file.")
    gh_path = shutil.which("gh")
    if not gh_path:
        _require_portable_github_auth(original)
        raise ValueError(
            "Active GitHub credentials are not available in hosts.yml and gh is "
            "not installed; use --git-auth-file PATH or --interactive to provide "
            "a token file"
        )
    env = github_environment(hosts_file.parents[2])
    try:
        result = subprocess.run(
            [gh_path, "auth", "token", "--hostname", host],
            check=False,
            capture_output=True,
            text=True,
            timeout=20,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(
            "gh could not read the active GitHub token; use --git-auth-file PATH "
            "or --interactive to provide a token file"
        ) from exc
    if result.returncode != 0:
        _require_portable_github_auth(original)
        raise ValueError(
            "gh could not read the active GitHub token; authenticate gh or use "
            "--git-auth-file PATH"
        )
    _require_portable_github_auth("", result.stderr)
    return _github_entry_with_token(entry, result.stdout, host).encode("utf-8")


def _github_host_entry_from_validated_path(hosts_path: str, host: str) -> Optional[str]:
    source = _credential_source_path(hosts_path, "GitHub CLI hosts file")
    with open(source, encoding="utf-8") as file_obj:
        return _github_host_entry_from_lines(file_obj.readlines(), host)


def _stage_github_auth(config: SetupConfig, payload_dir: str, local_home: str) -> None:
    if config.git_auth_token:
        payload = _github_token_entry(config.git_auth_token, config.git_host).encode("utf-8")
    elif config.git_auth_file:
        payload = _github_auth_payload_from_file(config.git_auth_file, config.git_host)
    else:
        payload = _github_auth_payload_from_active(
            os.path.join(local_home, ".config", "gh", "hosts.yml"),
            config.git_host,
        )
    destination = os.path.join(payload_dir, "secrets", "gh", "hosts.yml")
    _copy_existing_path_value(payload, destination)
    print("  Staged GitHub CLI credentials")


def _active_git_identity(local_home: str) -> dict[str, str]:
    """Read only the controller user's global Git author identity."""

    git_path = shutil.which("git")
    if not git_path:
        return {}
    environment = os.environ.copy()
    environment["HOME"] = local_home
    if os.environ.get("SUDO_USER"):
        environment["XDG_CONFIG_HOME"] = os.path.join(local_home, ".config")

    identity: dict[str, str] = {}
    for field, key, validator in (
        ("name", "user.name", validate_git_author_name),
        ("email", "user.email", validate_git_author_email),
    ):
        try:
            result = subprocess.run(
                [git_path, "config", "--global", "--get", key],
                check=False,
                capture_output=True,
                text=True,
                timeout=10,
                env=environment,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        value = (result.stdout or "").rstrip("\r\n")
        if result.returncode == 0 and value:
            identity[field] = validator(value)
    return identity


def _stage_git_identity(payload_dir: str, local_home: str) -> None:
    """Stage only the controller's public commit name and email."""

    identity = _active_git_identity(local_home)
    if not identity:
        return
    write_json_atomic(
        os.path.join(payload_dir, _GIT_IDENTITY_PAYLOAD_PATH),
        identity,
        mode=0o600,
        sort_keys=True,
    )
    print("  Staged Git author identity")


def _copy_existing_path_value(value: bytes, destination: str) -> None:
    os.makedirs(os.path.dirname(destination), mode=0o700, exist_ok=True)
    with open(destination, "wb") as file_obj:
        file_obj.write(value)
    os.chmod(destination, 0o600)


def _stage_claude_settings(source: str, destination: str) -> bool:
    """Keep controller credentials and provider selection out of the target login."""
    if not os.path.lexists(source):
        return False
    if os.path.islink(source):
        raise ValueError(f"Refusing to stage symlinked source path: {source}")
    # Stage only the bytes we checked, even if the controller CLI rewrites its file.
    content = read_regular_file(source, max_bytes=DEFAULT_JSON_MAX_BYTES, label="Claude settings")
    settings = parse_json(content)
    if not isinstance(settings, dict) or not isinstance(settings.get("env", {}), dict):
        raise ValueError("Claude settings and env must be JSON objects")
    credential_suffixes = ("_API_KEY", "_TOKEN", "_SECRET", "_PASSWORD", "_ACCESS_KEY", "_HEADERS")
    if set(CLAUDE_AUTH_SETTINGS).intersection(settings) or any(
        name.upper() in CLAUDE_AUTH_ENVIRONMENT or name.upper().endswith(credential_suffixes)
        for name in settings.get("env", {})
    ):
        print("  Warning: Skipping Claude settings.json with credential or provider overrides. "
              "Review settings and sign in on the target.")
        return False
    _copy_existing_path_value(content, destination)
    return True


_OPENCODE_SETTINGS = ("config.json", "opencode.json", "opencode.jsonc", "tui.json", "tui.jsonc", "cli.json")
_LOCAL_AGENT_FILES = (".env", ".env.*", "auth.json", ".credentials.json", ".npmrc", "hosts.yml")
_OPENCODE_LOCAL_FILES = ("node_modules", "basaltwater-context.js", ".basaltwater-context*")


def _managed_agent_skill(path: str, top_level: bool) -> bool:
    """Leave managed bundles to the target installer and its own inventory."""
    from lib.agent_skill_bundles import managed_entrypoint

    if os.path.isdir(path):
        entry = os.path.join(path, "SKILL.md")
    elif top_level and path.endswith(".md"):
        entry = path
    else:
        return False
    if not os.path.isfile(entry) or os.path.islink(entry) or os.stat(entry).st_size > 256 * 1024:
        return False
    return managed_entrypoint(read_regular_file(entry, max_bytes=256 * 1024, label="Agent skill"))


def _has_provider_overrides(settings: dict) -> bool:
    """Inspect nested provider, profile and MCP settings without logging their values."""
    pending: list[object] = [settings]
    while pending:
        entry = pending.pop()
        if isinstance(entry, list):
            pending.extend(entry)
            continue
        if not isinstance(entry, dict):
            continue
        for name, value in entry.items():
            key = name.lower().replace("_", "").replace("-", "")
            if key in {
                "api", "baseurl", "headers", "authorization", "auth", "environment", "env", "tls", "identity",
                "identities", "httpheaders", "httpheadershelper", "envhttpheaders", "credentialexport",
                "modelprovider", "modelproviders", "openaibaseurl", "chatgptbaseurl", "forcedloginmethod",
                "forcedloginworkspaceid", "forcedchatgptworkspaceid", "bearertokenenvvar",
            } or key.endswith(("apikey", "token", "secret", "password", "passphrase", "accesskey")):
                return True
            if key == "shellenvironmentpolicy" and isinstance(value, dict) and "set" in value:
                return True
            if key.endswith("url") and isinstance(value, str):
                try:
                    parts = urlsplit(value)
                except ValueError:
                    return True
                if parts.username is not None or parts.query or parts.fragment:
                    return True
            if isinstance(value, (dict, list)):
                pending.append(value)
    return False


def _stage_provider_settings(tool: str, source: str, destination: str) -> bool:
    """Keep inline provider credentials and endpoint overrides on the controller."""
    if not os.path.lexists(source):
        return False
    if os.path.islink(source):
        raise ValueError(f"Refusing to stage symlinked source path: {source}")
    label = "Codex" if tool == "codex" else "OpenCode"
    content = read_regular_file(source, max_bytes=DEFAULT_JSON_MAX_BYTES, label=f"{label} settings")
    if tool == "codex":
        try:
            settings = tomllib.loads(content.decode("utf-8"))
        except (ValueError, RecursionError):
            raise ValueError("Invalid Codex config.toml. Review the controller file.") from None
    else:
        settings = parse_opencode_config(content.decode("utf-8"))
    if _has_provider_overrides(settings):
        print(f"  Warning: Skipping {label} {os.path.basename(source)} with credential or provider "
              "overrides. Review settings and connect on the target.")
        return False
    _copy_existing_path_value(content, destination)
    return True


def _stage_active_agent_config(config: SetupConfig, payload_dir: str, local_home: str) -> None:
    config_sources = {
        "codex": (os.path.join(local_home, ".codex"), ("config.toml", "AGENTS.md", "skills", "rules")),
        "claude": (os.path.join(local_home, ".claude"), ("settings.json", "CLAUDE.md", "commands", "agents", "skills", "plugins")),
        "opencode": (os.path.join(local_home, ".config", "opencode"), (
            *_OPENCODE_SETTINGS, "AGENTS.md", "agent", "agents", "command", "commands",
            "mode", "modes", "plugin", "plugins", "skills", "themes", "tool", "tools",
        )),
        "gh": (os.path.join(local_home, ".config", "gh"), ("config.yml", "aliases.yml", "extensions")),
    }
    for tool, (source_dir, names) in config_sources.items():
        if tool not in config.selected_agent_tools():
            continue
        if os.path.islink(source_dir):
            raise ValueError(f"Refusing to stage symlinked source path: {source_dir}")
        destination = os.path.join(payload_dir, "config", tool)
        staged = False
        for name in names:
            source = os.path.join(source_dir, name)
            target = os.path.join(destination, name)
            if tool == "claude" and name == "settings.json":
                staged = _stage_claude_settings(source, target) or staged
            elif (tool == "codex" and name == "config.toml") or (tool == "opencode" and name in _OPENCODE_SETTINGS):
                staged = _stage_provider_settings(tool, source, target) or staged
            else:
                exclude = _LOCAL_AGENT_FILES
                if tool == "opencode":
                    exclude += _OPENCODE_LOCAL_FILES
                if tool == "codex" and name == "skills":
                    exclude += (".system",)
                staged = _copy_existing_path(
                    source, target, exclude=exclude, skip_managed_skills=name == "skills",
                ) or staged
        if staged:
            print(f"  Staged {tool} config")


def prepare_agent_payload(config: SetupConfig, payload_dir: str) -> None:
    config.github_auth_payload = False
    config.git_identity_payload = False
    if not (config.copy_agent_config or config.copy_agent_keys or config.has_agent_features()):
        return
    if (config.copy_agent_config or config.copy_agent_keys) and not config.selected_agent_tools():
        raise ValueError("Agent credentials or config require at least one --agent-tool")

    print(f"\n{'='*60}")
    print("Staging selected agent config and credentials...")
    print(f"{'='*60}")
    if config.dry_run:
        print("  [DRY RUN] Would stage selected agent config and credentials")
        return

    local_home = _local_user_home()
    os.makedirs(payload_dir, mode=0o700, exist_ok=True)
    if config.copy_agent_config:
        _stage_active_agent_config(config, payload_dir, local_home)

    if config.git_auth_source or config.git_auth_file or config.git_auth_token:
        if config.git_host != "github.com" or "gh" not in config.selected_agent_tools():
            raise ValueError("GitHub auth requires --gh and --git-host github.com")
        _stage_github_auth(config, payload_dir, local_home)

    for tool, source in config.agent_auth_files or []:
        if tool == "gh":
            _copy_existing_path_value(
                _github_auth_payload_from_file(source, config.git_host),
                os.path.join(payload_dir, "secrets", "gh", "hosts.yml"),
            )
        else:
            if tool == "codex":
                _warn_for_codex_auth_source(source)
            _stage_secret_file(
                source,
                os.path.join(payload_dir, "secrets", tool, _AGENT_AUTH_FILENAMES[tool]),
                f"{tool} credentials",
            )

    github_auth = os.path.isfile(
        os.path.join(payload_dir, "secrets", "gh", "hosts.yml")
    )
    if config.git_identity_source != "none":
        _stage_git_identity(payload_dir, local_home)
    config.github_auth_payload = github_auth
    config.git_identity_payload = os.path.isfile(
        os.path.join(payload_dir, _GIT_IDENTITY_PAYLOAD_PATH)
    )


def create_tar_from_dir(source_dir: str, *, exclude_payloads: bool = False) -> bytes:
    tar_buffer = io.BytesIO()
    with tarfile.open(fileobj=tar_buffer, mode='w:gz') as tar:
        def include(member):
            parts = member.name.removeprefix("./").split("/")
            return None if exclude_payloads and parts[0] in PAYLOAD_NAMES else member
        tar.add(source_dir, arcname=".", filter=include)
    return tar_buffer.getvalue()


def _create_payload_archive(source_dir: str) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name in PAYLOAD_NAMES:
            path = os.path.join(source_dir, name)
            if os.path.lexists(path):
                archive.add(path, arcname=name)
    return buffer.getvalue()


def create_argument_parser(description: str, allow_steps: bool = False) -> argparse.ArgumentParser:
    return create_setup_argument_parser(description, for_remote=False, allow_steps=allow_steps)


def _expand_remote_args(remote_args: list[str]) -> list[str]:
    """Split quoted remote arg fragments back into argv tokens for subprocess usage."""
    expanded_args: list[str] = []
    for arg in remote_args:
        expanded_args.extend(shlex.split(arg))
    return expanded_args


def _write_remote_args_file(build_dir: str, remote_arg_tokens: list[str]) -> str:
    """Persist runtime argv tokens outside the process table."""
    args_path = os.path.join(build_dir, REMOTE_ARGS_FILENAME)
    write_json_atomic(args_path, remote_arg_tokens, mode=0o600, indent=None)
    return args_path


def _default_root_storage_for_host(host) -> Optional[str]:
    if host.default_storage:
        return host.default_storage
    if host.facts and host.facts.default_root_storage:
        return host.facts.default_root_storage
    return None


def _default_template_storage_for_host(host) -> Optional[str]:
    if host.default_template_storage:
        return host.default_template_storage
    if host.facts and host.facts.default_template_storage:
        return host.facts.default_template_storage
    return None


def _is_storage_amount(value: str) -> bool:
    try:
        validate_memory_string(value, "--storage AMOUNT")
    except ValueError:
        return False
    return True


def _normalize_provisioned_target(config: SetupConfig) -> None:
    """Make the setup target the single source of truth for a guest IPv4."""
    if not isinstance(config.hosted_node, str) or not config.hosted_node:
        return

    raw_target = str(config.host).strip()
    configured_interface: Optional[ipaddress.IPv4Interface] = None
    if config.static_ipv4:
        try:
            parsed_configured = ipaddress.ip_interface(config.static_ipv4)
        except ValueError as exc:
            raise ValueError(f"Invalid --ip address: {config.static_ipv4}") from exc
        if not isinstance(parsed_configured, ipaddress.IPv4Interface):
            raise ValueError("Proxmox provisioning requires an IPv4 setup target")
        configured_interface = parsed_configured

    if "/" in raw_target:
        try:
            target_interface = ipaddress.ip_interface(raw_target)
        except ValueError as exc:
            raise ValueError(f"Invalid provisioned target address: {raw_target}") from exc
        if not isinstance(target_interface, ipaddress.IPv4Interface):
            raise ValueError("Proxmox provisioning requires an IPv4 setup target")
        if configured_interface and configured_interface != target_interface:
            raise ValueError(
                "The provisioned target and --ip describe different IPv4 interfaces; "
                "specify the address once as HOST[/PREFIX]"
            )
        config.host = str(target_interface.ip)
        config.static_ipv4 = str(target_interface)
        return

    try:
        target_address = ipaddress.ip_address(raw_target)
    except ValueError:
        if configured_interface is None:
            raise ValueError(
                "Proxmox provisioning requires an IPv4 target; use HOST or "
                "HOST/PREFIX after the setup type"
            )
        config.host = str(configured_interface.ip)
        config.static_ipv4 = str(configured_interface)
        return

    if not isinstance(target_address, ipaddress.IPv4Address):
        raise ValueError("Proxmox provisioning requires an IPv4 setup target")
    if configured_interface and configured_interface.ip != target_address:
        raise ValueError(
            "The provisioned target and --ip use different IPv4 addresses; "
            "specify the address once as HOST[/PREFIX]"
        )

    config.host = str(target_address)
    config.static_ipv4 = str(
        configured_interface or ipaddress.ip_interface(f"{target_address}/24")
    )


def _apply_hosted_proxmox_defaults(
    config: SetupConfig,
    workspace: Optional[str],
) -> None:
    """Resolve saved Proxmox host details and expand shorthand storage specs."""
    if not isinstance(config.hosted_node, str) or not config.hosted_node:
        return

    if config.machine_type == DEFAULT_MACHINE_TYPE:
        config.machine_type = "vm"

    guest_key_was_provided = bool(config.ssh_key)
    host = find_proxmox_host(str(config.hosted_node), workspace)
    registered_host_key = host.ssh_key if host else None
    if host:
        if config.hosted_node == host.name:
            config.hosted_node = host.address
        if not config.hosted_key and registered_host_key:
            config.hosted_key = registered_host_key
        if not config.hosted_bridge:
            config.hosted_bridge = host.default_bridge or (
                host.facts.default_bridge if host.facts else None
            )

    if not config.ssh_key:
        config.ssh_key = resolve_guest_ssh_key(
            registered_host_key,
            home=_local_user_home(),
        )
        # Keep the saved-host fallback visible to validation when no local
        # public key can be inspected.  The resulting error identifies the
        # missing guest identity instead of silently provisioning keyless VMs.
        if not config.ssh_key and registered_host_key:
            config.ssh_key = registered_host_key

    # A registered host with no key deliberately uses OpenSSH's default
    # identity/configuration. Keep that policy distinct from the guest key,
    # including when replaying a binding verified by migration.
    if host is None and not config.hosted_key and config.ssh_key and guest_key_was_provided:
        config.hosted_key = config.ssh_key

    if not validate_host(str(config.hosted_node)):
        return
    _normalize_provisioned_target(config)

    storage_specs = _normalize_nested_specs(config.container_storage)
    if not storage_specs:
        return

    root_pool = _default_root_storage_for_host(host) if host else None
    template_pool = _default_template_storage_for_host(host) if host else None
    root_pool = root_pool or "auto"
    template_pool = template_pool or "auto"
    updated_specs: list[list[str]] = []
    changed = False

    for spec in storage_specs:
        normalized = list(spec)
        if normalized and normalized[0] == "root":
            if len(normalized) == 2 and _is_storage_amount(normalized[1]):
                normalized = ["root", root_pool, normalized[1]]
                changed = True
            elif len(normalized) == 3 and normalized[1] in {"default", "host"}:
                normalized = ["root", root_pool, normalized[2]]
                changed = True
        elif normalized and normalized[0] == "template":
            if len(normalized) == 1:
                normalized = ["template", template_pool]
                changed = True
        elif normalized:
            if len(normalized) == 2 and _is_storage_amount(normalized[1]):
                normalized = [normalized[0], root_pool, normalized[1]]
                changed = True
            elif len(normalized) == 3 and normalized[1] in {"default", "host"}:
                normalized = [normalized[0], root_pool, normalized[2]]
                changed = True
        updated_specs.append(normalized)

    if changed:
        config.container_storage = updated_specs


def prepare_validated_runtime_config(
    config: SetupConfig,
    workspace: Optional[str],
) -> SetupConfig:
    """Apply saved-host defaults, resolve credentials, and validate a setup."""
    validate_kiosk_settings(config)
    _apply_hosted_proxmox_defaults(config, workspace)
    if not config.dry_run:
        require_no_pending_build_setup(config.host, workspace=workspace)
    if config.build_on is not None:
        from lib.build_setup import validate_build_setup_selection

        validate_build_setup_selection(config)
    runtime_config = prepare_runtime_config(config, workspace)
    validate_timezone_name(runtime_config.timezone)
    validate_blender_profile(runtime_config)
    validate_apt_packages(runtime_config.apt_packages)
    validate_agent_repositories(runtime_config.agent_repos)
    validate_agent_git_settings(runtime_config)
    validate_github_runner_settings(runtime_config)
    validate_browser_automation_settings(runtime_config)
    validate_notification_args(runtime_config.notify_specs)
    validate_ssl_email(runtime_config.ssl_email)
    validate_deploy_specs(runtime_config.deploy_specs)
    validate_configured_storage_specs(runtime_config)
    validate_web_interface_settings(runtime_config)
    validate_smb_mount_specs(runtime_config.smb_mounts)
    validate_samba_settings(runtime_config)
    validate_samba_share_specs(
        runtime_config.samba_shares,
        runtime_config.share_credentials,
    )
    validate_gogs_settings(runtime_config)
    validate_antistatic_settings(runtime_config)
    validate_homebox_settings(runtime_config)
    validate_kiosk_settings(runtime_config)
    validate_hosted_flags(runtime_config)
    validate_network_setup_settings(runtime_config)
    validate_rdp_settings(runtime_config)
    validate_samba_share_credentials(runtime_config)
    return runtime_config


def register_proxmox_setup_host(
    config: SetupConfig,
    workspace: Optional[str] = None,
) -> None:
    """Register a successfully configured ``server_proxmox`` host."""
    if config.system_type != "server_proxmox" or config.dry_run:
        return

    host = ProxmoxHost(
        name=config.friendly_name or config.host,
        address=config.host,
        user="root",
        ssh_key=config.ssh_key,
    )
    registered = sync_proxmox_host(host, workspace)
    print(f"Registered Proxmox host '{registered.name}' ({registered.address}).")


def adopt_verified_network_host(
    config: SetupConfig,
    runtime_config: SetupConfig,
    previous_host: str,
) -> Optional[str]:
    """Move saved setup identity to the controller-verified network address."""

    if runtime_config.activate_network and not runtime_config.dry_run:
        config.activate_network = False
    if runtime_config.host == previous_host:
        return None
    config.host = runtime_config.host
    return previous_host


def remove_replaced_setup_cache(previous_host: Optional[str], current_host: str) -> None:
    """Remove the obsolete cache key after the replacement host was saved."""

    if not previous_host:
        return
    previous_path = get_cache_path_for_host(previous_host)
    current_path = get_cache_path_for_host(current_host)
    if previous_path == current_path:
        return
    try:
        os.unlink(previous_path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        print(
            f"Warning: new host configuration was saved, but the old cache "
            f"could not be removed: {exc}"
        )


def run_remote_setup(config: SetupConfig, *, after_setup: Callable[[SetupConfig], int] | None = None,
                     publish_build_profile: Callable[[], None] | None = None,
                     resume_build_bootstrap: bool = False, retry_build_setup: bool = False) -> int:
    """Run one setup while preventing overlapping mutation of the same target."""
    validate_kiosk_settings(config)
    def profile(config: SetupConfig) -> int:
        if config.build_on is not None:
            from lib.build_client import BuildClientError
            from lib.build_setup import run_build_setup
            from lib.build_setup_sources import SourceCleanupUncertain
            from lib.state_read import StateReadError

            try:
                recovery_options = {"resume_bootstrap": True} if resume_build_bootstrap else {}
                if retry_build_setup:
                    recovery_options["retry_delivery"] = True
                return run_build_setup(config, apply_setup=_run_remote_setup_locked,
                                       publish_profile=publish_build_profile, **recovery_options)
            except (BuildSetupRecoveryRequired, StateReadError):
                raise
            except (BuildClientError, SourceCleanupUncertain, ValueError, OSError) as exc:
                print(f"Error: {exc}")
                return 1
        return _run_remote_setup_locked(config)

    def execute() -> int:
        from lib.headscale_setup import automated_setup, run_setup

        if resume_build_bootstrap or retry_build_setup:
            if config.build_on is None or config.dry_run or automated_setup(config):
                print("Error: Build setup recovery requires an applying setup with a saved builder and direct target SSH.")
                return 1
        elif not config.dry_run:
            require_no_pending_build_setup(config.host)
        with workspace_pinned_ssh(config.host if config.hosted_node else None):
            if automated_setup(config):
                result = run_setup(config, apply_setup=_run_remote_setup_locked, apply_profile=profile)
                if result == 0 and not config.dry_run and after_setup is not None:
                    return after_setup(config)
                return result
            return profile(config)

    lock_target = (
        "local"
        if config.host in {"localhost", "127.0.0.1", "::1"}
        else config.host.lower().rstrip(".")
    )
    try:
        if config.dry_run:
            return execute()
        with resource_lock("setup-target", lock_target):
            return execute()
    except (BuildSetupRecoveryRequired, ResourceBusyError) as exc:
        print(f"Error: {exc}")
        return 1


@contextmanager
def _target_setup_lock():
    """Share the target-side locks used by SSH-driven setup."""
    descriptors = []
    try:
        for path in _TARGET_SETUP_LOCK_PATHS:
            fd = os.open(path, os.O_NOFOLLOW | os.O_CREAT | os.O_RDONLY | os.O_NONBLOCK, 0o600)
            descriptors.append(fd)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                raise ValueError(f"Unsafe setup lock: {path}")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        for fd in reversed(descriptors):
            os.close(fd)


def _run_remote_setup_locked(config: SetupConfig, *, expected_releases: object = None,
                             client_preparation: bool = False) -> int:
    expected_json = None
    if expected_releases is not None:
        from lib.build_protocol import encode_document

        if not config.artifact_deployments or config.build_target_enrollment is not None or config.disable_build_target:
            raise ValueError("Expected releases require artifact profile replay without enrollment changes")
        expected_json = encode_document(expected_releases, maximum=16 * 1024).decode("utf-8")
    setup_timeout = validate_positive_integer(
        os.environ.get("BASALTWATER_SETUP_TIMEOUT", "14400"), "Setup timeout",
    )
    _LAST_REMOTE_ACCESS_DETAILS.clear()
    relay_prompts = bool(config.enable_cloudflare and sys.stdin.isatty() and sys.stdout.isatty())
    prompt_options = {"on_input_request": answer_setup_prompt, "interactive": True} if relay_prompts else {}
    is_local = config.host in {"localhost", "127.0.0.1", "::1"}
    bootstrap_target = config.custom_steps == "bootstrap_build_target"
    runner_setup = not (config.custom_steps or client_preparation) and (
        config.system_type == GITHUB_RUNNER_PROFILE or config.enable_github_runner or config.disable_github_runner
    )
    
    if is_local and not config.dry_run and os.geteuid() != 0:
        print("Error: Local setup requires root privileges. Please run with sudo.")
        return 1
    if is_local and not config.dry_run:
        try:
            require_runtime_source(Path(SCRIPT_DIR).parent)
        except (OSError, ValueError) as exc:
            print(f"Error: {exc}. Use a root-owned system install for local setup.")
            return 1

    remote_user = "root"
    control_path: Optional[str] = None
    if not is_local:
        control_path = get_ssh_control_path(
            config.host,
            remote_user,
            config.ssh_key,
        )
        if not config.dry_run and not ensure_remote_sudo(
            config.host,
            remote_user,
            config.ssh_key,
            control_path=control_path,
        ):
            return 1

    scratch_parent = os.path.abspath(os.environ.get("TMPDIR") or DEFAULT_SETUP_TMPDIR)
    try:
        validate_filesystem_path(scratch_parent)
        build_dir = tempfile.mkdtemp(prefix="basaltwater_setup_build_", dir=scratch_parent)
    except (OSError, ValueError) as exc:
        print(f"Error allocating setup staging under {scratch_parent}: {exc}")
        return 1
    try:
        copy_project_files(build_dir)
        
        if config.deploy_specs and not config.artifact_deployments:
            deploy_dir = os.path.join(build_dir, "deployments")
            os.makedirs(deploy_dir, exist_ok=True)
            try:
                prepare_deployments(config, deploy_dir)
            except (RuntimeError, ValueError, OSError) as exc:
                print(f"Error preparing deployments: {exc}")
                return 1

        if config.copy_agent_config or config.copy_agent_keys or config.has_agent_features():
            agent_payload_dir = os.path.join(build_dir, AGENT_PAYLOAD_DIRNAME)
            prepare_agent_payload(config, agent_payload_dir)
            config.agent_payload = True

        if (
            config.device_pairing_auth_file
            or config.device_pairing_auth_username
            or config.device_pairing_auth_password
        ):
            pairing_payload_dir = os.path.join(
                build_dir, DEVICE_PAIRING_PAYLOAD_DIRNAME
            )
            prepare_device_pairing_payload(config, pairing_payload_dir)
            config.device_pairing_payload = True

        if config.web_panel_auth_password is not None:
            web_panel_payload_dir = os.path.join(
                build_dir, WEB_PANEL_PAYLOAD_DIRNAME
            )
            prepare_web_panel_payload(config, web_panel_payload_dir)
            config.web_panel_payload = True

        try:
            config.ci_registration_payload = prepare_registration_payload(
                config, os.path.join(build_dir, RUNNER_PAYLOAD_NAME),
            )
        except (OSError, ValueError) as exc:
            shutil.rmtree(os.path.join(build_dir, RUNNER_PAYLOAD_NAME), ignore_errors=True)
            print(f"Warning: GitHub runner registration deferred: {exc}")
            print("  Setup will continue. Retry registration through setup or the HTTPS web panel.")
            config.ci_registration_payload = False

        remote_arg_tokens = _expand_remote_args(config.to_remote_args())
        if client_preparation:
            remote_arg_tokens.append("--prepare-tailscale-client")
        if expected_json is not None:
            remote_arg_tokens.extend(("--artifact-releases-json", expected_json))
        if config.agent_auth_source == "login" and config.install_codex:
            interactive = sys.stdin.isatty() and sys.stdout.isatty()
            remote_arg_tokens.extend(("--agent-auth-mode", "login" if interactive else "check"))
        _write_remote_args_file(build_dir, remote_arg_tokens)
        remote_args_path = os.path.join(REMOTE_INSTALL_DIR, REMOTE_ARGS_FILENAME)
        command_tokens = [
            sys.executable,
            "-I",
            "-B",
            "-u",
            os.path.join(REMOTE_INSTALL_DIR, "remote_setup.py"),
            "--args-file",
            remote_args_path,
        ]
        
        if config.dry_run:
            print("\n" + "=" * 60)
            print("[DRY RUN] Would execute:")
            if is_local:
                print(f"  Copy files to {REMOTE_INSTALL_DIR}")
                print(f"  Run: {shlex.join(command_tokens)}")
            else:
                print(f"  Upload files to {config.host}:{REMOTE_INSTALL_DIR}")
                print(f"  Run: {shlex.join(command_tokens)}")
            print("  Refuse retired infra-tools installations; migrate with the documented intermediate version")
            if runner_setup:
                print("  Wait for managed legacy runner jobs and stop idle legacy runners before upgrading")
            if config.artifact_deployments:
                print("  Reconcile retained target artifacts (controller deployment required for missing inputs)")
            if config.activate_network:
                print("  Verify SSH on every requested address, then persist the network change")
            print("=" * 60)
            return 0

        if not client_preparation and not config.custom_steps:
            from lib.setup_releases import stage_release_pages

            stage_release_pages(config, Path(build_dir))

        # Keep the controller's provider overrides out of
        # both local setup children and SSH's optional environment forwarding.
        setup_env = os.environ.copy()
        for name in (
            "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GH_CONFIG_DIR",
            "OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "OPENAI_BASE_URL", "CODEX_HOME",
            *ANTIGRAVITY_AUTH_ENVIRONMENT,
            *CLAUDE_AUTH_ENVIRONMENT, *OPENCODE_AUTH_ENVIRONMENT,
        ):
            setup_env.pop(name, None)
        for name in list(setup_env):
            if name.startswith(ANTIGRAVITY_AUTH_ENVIRONMENT_PREFIXES):
                setup_env.pop(name, None)
        setup_env["LC_ALL"] = "C"
        if is_local:
            print(f"\n{'='*60}")
            print("Running setup locally...")
            print(f"{'='*60}")
            
            setup_env[PROMPT_RELAY_ENV] = "1" if relay_prompts else "0"
            
            try:
                with _target_setup_lock(), payload_workspace(setup_timeout) as payload:
                    move_payloads(build_dir, payload)
                    from lib.setup_upgrade import prepare_target_runtime
                    if bootstrap_target:
                        prepare_target_runtime(build_dir, config.username, bootstrap_build_target=True)
                    elif runner_setup:
                        prepare_target_runtime(build_dir, config.username, upgrade_github_runner=True)
                    else:
                        prepare_target_runtime(build_dir, config.username)
                    with link_payloads(payload, REMOTE_INSTALL_DIR):
                        command_tokens[-1] = os.path.join(payload, REMOTE_ARGS_FILENAME)
                        returncode = run_streamed(
                            command_tokens, timeout=setup_timeout,
                            on_output=_relay_setup_output, env=setup_env, cwd=REMOTE_INSTALL_DIR,
                            **prompt_options,
                        )
                return finish_network_transition(config, returncode)
            except Exception as e:
                print(f"Error running local setup: {e}")
                return finish_network_transition(config, 1)
        else:
            runtime_data = create_tar_from_dir(build_dir, exclude_payloads=True)
            private_data = _create_payload_archive(build_dir)
            tar_data = runtime_data + private_data
            
            # Receive code into a private staging tree before touching either
            # installation. Only the bounded first archive is consumed here;
            # the private payload archive remains on stdin for setup_payloads.
            stage_parent = os.path.dirname(REMOTE_INSTALL_DIR)
            preflight = shlex.join([
                "/usr/bin/python3", "-I", "-c", _REMOTE_STAGING_PREFLIGHT, stage_parent,
                *_TARGET_SETUP_LOCK_PATHS,
            ])
            remote_shell_cmd = (
                'set -eu; '
                'umask 022; '
                'acquire_setup_lock() { '
                'flock --exclusive --nonblock --conflict-exit-code 75 "$1" || { '
                'status=$?; '
                'if [ "$status" -eq 75 ]; then '
                'printf "Error: target %s lock is busy. Wait for setup or maintenance to finish, then retry.\\n" "$2" >&2; '
                'fi; exit "$status"; }; }; '
                f'{preflight}; '
                f'exec 8<{shlex.quote(_TARGET_SETUP_LOCK_PATHS[0])}; acquire_setup_lock 8 "setup bootstrap"; '
                f'exec 9<{shlex.quote(_TARGET_SETUP_LOCK_PATHS[1])}; acquire_setup_lock 9 setup; '
                f'basaltwater_stage=$(mktemp -d {shlex.quote(stage_parent)}/.basaltwater-stage.XXXXXX); '
                "trap 'rm -rf \"$basaltwater_stage\"' EXIT; "
                f'head -c {len(runtime_data)} | tar xzf - -C "$basaltwater_stage" --no-same-owner --no-same-permissions; '
                'cd "$basaltwater_stage"; '
                f'export {PROMPT_RELAY_ENV}={"1" if relay_prompts else "0"}; '
                f'python3 -E -s -B -u -m lib.setup_upgrade --username {shlex.quote(config.username)}'
                + (' --bootstrap-build-target' if bootstrap_target else '')
                + (' --upgrade-github-runner' if runner_setup else '') + '; '
                f'cd {shlex.quote(REMOTE_INSTALL_DIR)}; '
                f'python3 -E -s -B -u -m lib.setup_payloads --timeout {setup_timeout} --payload-bytes {len(private_data)}'
            )
            batch_mode = ssh_batch_mode()
            ssh_cmd = build_ssh_command(
                config.host,
                remote_user,
                config.ssh_key,
                remote_command=shlex.join([
                    "timeout", "--signal=TERM", "--kill-after=10s", str(setup_timeout),
                    "/bin/bash", "-o", "pipefail", "-c", remote_shell_cmd,
                ]),
                batch_mode=batch_mode,
                connect_timeout=30,
                server_alive_interval=30,
                control_path=control_path,
                allow_host_key_prompt=True,
            )
            
            received_output = False

            def relay_remote_output(line: str) -> None:
                nonlocal received_output
                received_output = received_output or bool(line.strip())
                _relay_setup_output(line)

            try:
                returncode = run_streamed(
                    ssh_cmd,
                    timeout=ssh_process_timeout(setup_timeout, batch_mode=batch_mode),
                    on_output=relay_remote_output,
                    input_data=tar_data, env=setup_env,
                    interactive=not batch_mode,
                    **({"on_input_request": answer_setup_prompt} if relay_prompts else {}),
                )
                if returncode != 0 and not received_output:
                    print(
                        f"Error: SSH setup command exited with status {returncode} without target output. "
                        "Check the target's SSH logs and setup lock holders before retrying."
                    )
                return finish_network_transition(config, returncode)
            except Exception as e:
                print(f"Error running remote setup: {e}")
                return finish_network_transition(config, 1)

    finally:
        if os.path.exists(build_dir):
            shutil.rmtree(build_dir)


def _relay_setup_output(line: str) -> None:
    _record_remote_access_output(line)
    print(line, end="", flush=True)


def setup_main(system_type: str, description: str, success_msg_fn: Callable[[SetupConfig], None]) -> int:
    allow_steps = (system_type == "custom_steps")
    parser = create_argument_parser(description, allow_steps)
    
    if argcomplete:
        argcomplete.autocomplete(parser)
    
    args = parser.parse_args()
    if getattr(args, 'workspace', None):
        try:
            validate_workspace_dir(args.workspace)
        except ValueError as e:
            print(f"Error: {e}")
            return 1
        set_workspace_dir(args.workspace)

    try:
        if getattr(args, "interactive", False) is True:
            run_interactive_setup(args, system_type)
        prompt_for_missing_passwords(args, system_type)
    except (EOFError, KeyboardInterrupt, ValueError) as exc:
        print(f"Error: {exc}")
        return 1

    explicit_ipv4 = getattr(args, "static_ipv4", None)
    if getattr(args, "hosted_node", None) and isinstance(explicit_ipv4, str) and explicit_ipv4:
        print(
            "Error: --ip is redundant with --provision-on; put the guest address "
            "and optional prefix in the positional HOST[/PREFIX] target"
        )
        return 1
    
    from lib.headscale_setup import automated_setup, preflight_setup, print_setup_plan
    from lib.headscale_selection import validate_final_selection

    try:
        from lib.headscale_selection import resolve_cli_selection
        from lib.headscale_config import merge_headscale_settings
        from lib.cache import load_setup_command

        cached = load_setup_command(args.host)
        if vars(args).get("tailscale_server") is not None:
            resolve_cli_selection(args, cached)
        config = SetupConfig.from_args(args, system_type)
        config.validate_agent_provider_selection()
        if cached is not None:
            for name, value in merge_headscale_settings(cached, config).items():
                setattr(config, name, value)
        validate_final_selection(config, workspace=getattr(args, "workspace", None))
        if automated_setup(config) and config.dry_run:
            validate_configured_storage_specs(config)
            preflight_setup(config, workspace=getattr(args, "workspace", None))
            return print_setup_plan(config)
    except (ValueError, OSError) as exc:
        print(f"Error: {exc}")
        return 1

    if not validate_username(config.username):
        print(f"Error: Invalid username: {config.username}")
        return 1

    if config.hosted_node and config.activate_network is True:
        print(
            "Error: --activate-network is for patching an existing Proxmox "
            "guest; provisioned guests boot directly on their requested address"
        )
        return 1

    try:
        from lib.build_enrollment_cli import prepare_cli_build_enrollments

        prepare_cli_build_enrollments(config, args, workspace=getattr(args, "workspace", None))
        runtime_config = prepare_validated_runtime_config(
            config,
            getattr(args, "workspace", None),
        )
        if automated_setup(runtime_config):
            preflight_setup(runtime_config, workspace=getattr(args, "workspace", None))
            config.headscale_registration_id = runtime_config.headscale_registration_id
            config.headscale_registration_binding = runtime_config.headscale_registration_binding
    except ValueError as e:
        print(f"Error: {e}")
        return 1

    if not validate_host(config.host):
        print(f"Error: Invalid IP address or hostname: {config.host}")
        return 1

    # Provision a Proxmox guest as the first phase of regular setup.
    if config.hosted_node:
        if config.machine_type == "vm":
            from lib.proxmox_vm import provision_vm, VMAlreadyExists

            print(f"\n{'='*60}")
            print(f"Provisioning VM on {config.hosted_node}...")
            print(f"{'='*60}")

            try:
                provision_vm(config, image=config.vm_image)
            except VMAlreadyExists:
                if config.storage_mounts or config.storage_caches:
                    print(
                        "Error: named VM data disks and caches are provisioning-only; "
                        "refusing to adopt disks on an existing unsaved VM"
                    )
                    return 1
                print("  ✓ VM already provisioned, skipping creation")
            except Exception as e:
                print(f"\n✗ Failed to provision VM: {e}")
                return 1
        else:
            from lib.proxmox_node import provision_container, ContainerAlreadyExists

            print(f"\n{'='*60}")
            print(f"Provisioning LXC container on {config.hosted_node}...")
            print(f"{'='*60}")

            try:
                provision_container(config)
            except ContainerAlreadyExists:
                print("  ✓ Container already provisioned, skipping creation")
            except Exception as e:
                print(f"\n✗ Failed to provision container: {e}")
                return 1

        try:
            runtime_config = prepare_validated_runtime_config(
                config,
                getattr(args, "workspace", None),
            )
        except ValueError as e:
            print(f"Error: {e}")
            return 1

    print_setup_summary(config, description)
    
    if not config.dry_run:
        store_cli_credentials(config)
        save_setup_command(config, operation="setup", checkpoint=True)
    
    previous_host = config.host
    replaced_cache_host: Optional[str] = None
    start_time = time.time()
    returncode = 1
    build_options = {}
    if config.build_on and not config.dry_run:
        build_options["publish_build_profile"] = lambda: save_setup_command(
            config, start_time=start_time, success=True, operation="setup",
        )
    try:
        returncode = run_remote_setup(runtime_config, **build_options)
        if returncode == 0:
            replaced_cache_host = adopt_verified_network_host(
                config,
                runtime_config,
                previous_host,
            )
    except (ValueError, RuntimeError, OSError) as exc:
        if not automated_setup(config):
            raise
        returncode = 1
        print(f"Error: automated Headscale setup failed: {exc}")
    finally:
        config.headscale_registration_id = runtime_config.headscale_registration_id
        config.headscale_registration_binding = runtime_config.headscale_registration_binding
        end_time = time.time()
        success = (returncode == 0)
        if not config.dry_run:
            save_setup_command(config, start_time, end_time, success, operation="setup")

    if replaced_cache_host:
        remove_replaced_setup_cache(replaced_cache_host, config.host)
    
    if returncode != 0:
        print(f"\n✗ Setup failed (exit code: {returncode})")
        return 1

    try:
        register_proxmox_setup_host(config, getattr(args, "workspace", None))
    except ValueError as exc:
        print(f"\n✗ Setup completed, but Proxmox host registration failed: {exc}")
        return 1
    
    print()
    print("=" * 60)
    print("Setup Complete!")
    print("=" * 60)
    success_msg_fn(config)
    if "t3code" in (config.web_interfaces or []):
        print()
        if config.t3_panel_pairing:
            print("  Open Agents → T3 Code in the HTTPS Basaltwater panel to enroll devices.")
        elif "t3code" in (config.device_pairing_providers or []):
            print("Protected T3 Code device enrollment:")
            print(
                "  Use the T3 Code pairing HTTPS endpoint shown in setup output."
            )
            print("  Sign in with the configured Basic Auth account, then pair this browser.")
        else:
            print("T3 Code pairing (one-time):")
            print(f"  basaltw agent web pair {config.host} {config.username}")
            if config.ssh_key:
                print(
                    f"  Add --key {config.ssh_key} if the SSH key is not your "
                    "default identity"
                )
    print("=" * 60)
    
    return 0

"""Deployment orchestration - shared between local and remote environments."""

from __future__ import annotations
import errno
import hashlib
import fcntl
import os
import shlex
import shutil
import re
import secrets
import socket
import sqlite3
import stat
import tempfile
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any, IO, Iterable, Optional

from lib.remote_utils import USER_SHELL_ENV_OPTIONS, run
from lib.setup_directories import check_directory_path, directory_fd
from lib.local_http import open_loopback
from lib.operation_state import OperationRecord, OperationStateError, OperationStateStore
from lib.atomic_io import (
    create_file_durable, ensure_directory_durable, exchange_paths, fsync_tree, remove_file_durable, rename_path_durable, storage_exhausted,
    write_json_atomic, write_text_atomic,
)
from lib.state_read import StateReadError, read_state_object
from lib.static_release import snapshot_static_release
from lib.unit_transaction import UnitRecoveryError, inspect_unit_state, snapshot_unit_file
from lib.deploy_utils import (
    PENDING_SERVICE_CHECKS,
    create_safe_directory_name,
    detect_project_type,
    extract_repo_name,
    get_project_root,
    save_deployment_metadata,
    should_redeploy
)
from lib.systemd_service import cleanup_service, create_managed_service, run_release_check
from lib.builds.artifacts import unpack_artifact
from lib.builds.protocol import parse_build_request, request_digest
from lib.builds.runtime import validate_prebuilt_runtime
from lib.project_manifest import (
    Component,
    Manifest,
    artifact_paths,
    has_placeholder,
    render_template,
)
from lib.validation import validate_filesystem_path
from lib.validators import validate_username
from lib.node_toolchain import is_supported_node
from lib.project_build_tools import node_build_command, node_cli, source_has_marker
from lib.managed_storage import guarded_deployment
from lib.maintenance_defaults import build_node_restore_marker
from lib.runtime_bindings import resolve_runtime_binding


SYSTEMD_UNIT_DIR = "/etc/systemd/system"


class DeploymentOrchestrator:
    
    def __init__(self, base_dir: str = "/var/www", deploy_user: str = "web-deploy", deploy_group: str = "web-deploy"):
        self.base_dir = base_dir
        self.deploy_user = deploy_user
        self.deploy_group = deploy_group

    def _get_persistent_root(self, app_name: str) -> str:
        return os.path.join(self.base_dir, ".basaltwater_shared", app_name)
    
    def _ensure_dir(self, path: str) -> None:
        ensure_directory_durable(path)

    @staticmethod
    def _copy_deployment_source(source_path: str, staging_path: str) -> None:
        """Copy repository files without following links out of the source tree."""
        if os.path.islink(source_path):
            raise ValueError(f"Deployment source is a symlink: {source_path}")

        def copy_regular(source, destination):
            descriptor = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, "rb") as original:
                if not stat.S_ISREG(os.fstat(original.fileno()).st_mode):
                    raise ValueError(f"Deployment source file must be regular: {source}")
                with open(destination, "wb") as copied:
                    shutil.copyfileobj(original, copied)
            shutil.copystat(source, destination, follow_symlinks=False)
            return destination

        shutil.copytree(source_path, staging_path, dirs_exist_ok=True, symlinks=True, copy_function=copy_regular)
        for current, directories, files in os.walk(staging_path, followlinks=False):
            for name in (*directories, *files):
                candidate = os.path.join(current, name)
                if os.path.islink(candidate):
                    raise ValueError(f"Deployment source contains a symlink: {candidate}")

    def _get_command_error(self, result: Any, fallback: str) -> str:
        """Extract a concise error message from a command result."""
        stderr = getattr(result, 'stderr', '') or ''
        stdout = getattr(result, 'stdout', '') or ''
        output = stderr.strip() or stdout.strip() or fallback
        return output[:500]

    def _get_used_ports(self, exclude_services: Optional[set[str]] = None) -> set[int]:
        """Get set of ports currently used by basaltwater services."""
        used_ports: set[int] = set()
        excluded = exclude_services or set()
        try:
            if not os.path.exists("/etc/systemd/system"):
                return used_ports
                
            files = os.listdir("/etc/systemd/system")
            for f in files:
                service_name = f.removesuffix(".service")
                if (
                    service_name not in excluded
                    and (f.startswith("node-") or f.startswith("app-"))
                    and f.endswith(".service")
                ):
                    path = os.path.join("/etc/systemd/system", f)
                    try:
                        with open(path, 'r') as service_file:
                            content = service_file.read()
                            match = re.search(r'-p (\d+)', content)
                            if match:
                                used_ports.add(int(match.group(1)))
                            match = re.search(r'(?<!\S)--?port\s+(\d+)', content)
                            if match:
                                used_ports.add(int(match.group(1)))
                            for match in re.finditer(r'(?:PORT=|LISTEN_ADDR=[^\n]*:|GOCLICK_ADDR=[^\n]*:)(\d+)', content):
                                used_ports.add(int(match.group(1)))
                    except OSError:
                        pass
        except OSError:
            pass
        return used_ports

    def _find_free_port(self, start_port: int, reserved: Optional[set[int]] = None) -> int:
        """Find the first free port starting from start_port."""
        used_ports = self._get_used_ports()
        used_ports.update(reserved or set())
        port = start_port
        while port < 65535:
            if port in used_ports:
                port += 1
                continue
            
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                try:
                    s.bind(('127.0.0.1', port))
                    return port
                except OSError:
                    port += 1
        raise RuntimeError("No free ports available")

    def _capped_identity(self, prefix: str, raw_name: str) -> str:
        base = f"{prefix}-{self._sanitize_user_part(raw_name)}"
        if len(base) <= 31:
            return base
        digest = hashlib.sha1(base.encode()).hexdigest()[:8]
        return f"{base[:22].rstrip('-_')}-{digest}"

    def get_deployment_path(self, domain: Optional[str], path: str, git_url: str) -> str:
        dir_name = create_safe_directory_name(domain, path)
        
        repo_name = extract_repo_name(git_url)
        
        if dir_name:
            return os.path.join(self.base_dir, dir_name)
        else:
            return os.path.join(self.base_dir, repo_name)

    def _validate_release_destination(self, dest_path: str) -> None:
        """Keep active releases separate from the deployment's control/data paths."""
        validate_filesystem_path(dest_path, must_exist=False)
        if os.path.islink(dest_path) or (os.path.lexists(dest_path) and not os.path.isdir(dest_path)):
            raise ValueError(f"Release path must be a directory, not a link: {dest_path}")
        base = os.path.realpath(self.base_dir)
        destination = os.path.realpath(dest_path)
        if os.path.commonpath((base, destination)) != base or destination == base:
            raise ValueError(f"Release path must be inside the deployment base: {dest_path}")
        state = os.path.realpath(os.path.join(self.base_dir, ".basaltwater_shared"))
        if os.path.commonpath((state, destination)) in {state, destination}:
            raise ValueError(f"Release path must not overlap deployment state: {dest_path}")

    def _open_deployment_lock(self, dest_path: str) -> IO[str]:
        """Serialize both release paths and reject unresolved prior operations."""
        self._validate_release_destination(dest_path)
        shared_root = os.path.join(self.base_dir, ".basaltwater_shared")
        app_root = self._get_persistent_root(os.path.basename(dest_path))
        for directory in (shared_root, app_root):
            if os.path.islink(directory):
                raise ValueError(f"Deployment state directory must not be a link: {directory}")
            self._ensure_dir(directory)
        descriptor = os.open(
            os.path.join(shared_root, ".manifest-deploy.lock"),
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600,
        )
        handle = os.fdopen(descriptor, "a+", encoding="utf-8")
        try:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise ValueError("Deployment lock must be a regular file")
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            for filename in ("manifest-operation.json", "static-operation.json"):
                marker = os.path.join(app_root, filename)
                record = OperationStateStore(marker).load()
                if record is not None:
                    raise OperationStateError(
                        f"Unfinished {record.operation_type} operation {record.operation_id} "
                        f"is recorded in {marker} at phase {record.phase}; "
                        "reconcile the release and services using docs/operations/transaction-recovery.md before retrying"
                    )
            self._finish_interrupted_cleanup(dest_path, app_root)
            return handle
        except BaseException:
            handle.close()
            raise

    def _finish_interrupted_cleanup(self, dest_path: str, app_root: str) -> None:
        """Remove trees that a completed operation no longer needed.

        The caller holds the deployment lock and has ruled out an unfinished
        operation. Only sibling names recorded by the last result qualify, and
        only while the live tree still matches that result. An operator may
        since have chosen another release and kept these trees as evidence.
        """
        prefix = os.path.join(os.path.dirname(dest_path), f".{os.path.basename(dest_path)}.")
        for filename in ("manifest-operation.json", "static-operation.json"):
            try:
                last = read_state_object(os.path.join(app_root, filename + ".last.json")) or {}
                context = last["operation"]["context"]
                live = self._tree_identity(dest_path)
                succeeded = last["outcome"] == "succeeded"
                if succeeded != (live is not None and live[1] == context.get("release_inode")):
                    continue
                unused = (("backup_path", "workspace_path") if succeeded
                          else ("staging_path", "workspace_path", "failed_path"))
                paths = [context[key] for key in unused if isinstance(context.get(key), str)]
            except (StateReadError, KeyError, TypeError, AttributeError):
                continue  # This record is evidence only and must not block a release.
            self._discard_candidates(*(
                path for path in paths
                if path.startswith(prefix) and os.path.dirname(path) == os.path.dirname(prefix)
                and os.path.isdir(path) and not os.path.islink(path)
            ))
    
    @staticmethod
    def _unused_sibling(dest_path: str, purpose: str) -> str:
        """Name a private tree beside the release without creating it.

        Rollback must work on a full filesystem, where even an empty temporary
        directory can fail. The deployment lock excludes other owners.
        """
        while True:
            path = os.path.join(os.path.dirname(dest_path),
                                f".{os.path.basename(dest_path)}.{purpose}-{secrets.token_hex(8)}")
            if not os.path.lexists(path):
                return path

    @staticmethod
    def _tree_identity(path: str) -> Optional[tuple[int, int]]:
        """Identify a release tree wherever a rename has put it."""
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return None
        return info.st_dev, info.st_ino

    def _observe_activation(
        self, candidate: tuple[int, int], staging_path: str, dest_path: str, backup_path: Optional[str],
    ) -> tuple[bool, bool, str, Optional[str]]:
        """Find both trees after an activation step failed, possibly after its effect.

        Returns whether the candidate is live, whether the previous release was
        moved, and the paths that now hold an unused candidate and that release.
        """
        activated = self._tree_identity(dest_path) == candidate
        if activated:
            if backup_path and os.path.lexists(staging_path):
                backup_path = staging_path  # The swap finished before the backup got its name.
            staging_path = ""
        return activated, bool(backup_path) and os.path.exists(backup_path), staging_path, backup_path

    @staticmethod
    def _activate_tree(staging_path: str, dest_path: str, backup_path: Optional[str]) -> None:
        """Make the staged tree live and keep the previous one at its backup path.

        Swapping both trees in one step keeps every static file available.
        Filesystems without that support get two renames with a short gap.
        """
        if backup_path and exchange_paths(staging_path, dest_path):
            rename_path_durable(staging_path, backup_path)
            return
        if backup_path:
            rename_path_durable(dest_path, backup_path)
        rename_path_durable(staging_path, dest_path)

    @staticmethod
    def _discard_candidates(*directories: str) -> None:
        """Remove this operation's private trees that never became the release."""
        for directory in directories:
            if directory and os.path.exists(directory):
                try:
                    shutil.rmtree(directory)
                except OSError as exc:
                    print(f"  ⚠ Staging cleanup failed at {directory}: {exc}")

    @guarded_deployment
    def deploy_from_archive(self, source_path: str, domain: Optional[str], path: str,
                           git_url: str, commit_hash: Optional[str],
                           full_deploy: bool = True, keep_source: bool = False) -> dict[str, Any]:
        """Deploy a ready-to-serve non-manifest tree through an atomic release swap."""
        del keep_source
        dest_path = self.get_deployment_path(domain, path, git_url)
        self._validate_release_source(source_path, dest_path)
        with self._open_deployment_lock(dest_path):
            return self._deploy_static_release(
                source_path, dest_path, domain, path, git_url, commit_hash, full_deploy,
            )

    def _validate_release_source(self, source_path: str, dest_path: str) -> None:
        """Keep source copying and cleanup outside the active release tree."""
        self._validate_release_destination(dest_path)
        validate_filesystem_path(source_path, must_exist=True)
        if os.path.islink(source_path) or not os.path.isdir(source_path):
            raise ValueError(f"Deployment source must be a directory, not a link: {source_path}")
        source = os.path.realpath(source_path)
        destination = os.path.realpath(dest_path)
        if os.path.commonpath((source, destination)) in {source, destination}:
            raise ValueError("Deployment source and release paths must not overlap")

    def _deploy_static_release(
        self, source_path: str, dest_path: str, domain: Optional[str], path: str,
        git_url: str, commit_hash: Optional[str], full_deploy: bool,
    ) -> dict[str, Any]:
        """Stage, activate and recover a static release under the deployment lock."""
        from lib.deploy_utils import is_ruby_project

        if is_ruby_project(source_path) or (
            os.path.isdir(dest_path) and is_ruby_project(dest_path)
        ):
            raise RuntimeError(
                "Refusing to modify this Ruby/Rails deployment; Ruby/Rails "
                "deployments are no longer supported by Basaltwater."
            )

        if detect_project_type(source_path) == "node":
            raise RuntimeError(
                "Automatic Node deployments are no longer supported; declare "
                "build commands and output in basaltwater.json"
            )

        if self._app_unit_names(dest_path):
            raise RuntimeError(
                "Static deployment cannot replace a release with managed services; "
                "deploy an all-static basaltwater.json manifest first to retire those services"
            )

        if not should_redeploy(dest_path, git_url, commit_hash, full_deploy):
            project_type = detect_project_type(dest_path)
            print(f"Skipping {dest_path} (already at commit {commit_hash})...")
            return {
                'dest_path': dest_path,
                'domain': domain,
                'path': path,
                'project_type': project_type,
                'serve_path': get_project_root(dest_path, project_type),
                'needs_proxy': False,
                'backend_port': None,
                'skipped': True,
            }

        parent_dir = os.path.dirname(dest_path)
        os.makedirs(parent_dir, exist_ok=True)
        staging_path = ""
        backup_path: Optional[str] = None
        candidate: Optional[tuple[int, int]] = None
        activated = False
        release_displaced = False
        store = OperationStateStore(os.path.join(
            self._get_persistent_root(os.path.basename(dest_path)), "static-operation.json",
        ))
        operation: Optional[OperationRecord] = None
        retain = False
        try:
            operation = store.begin("static_deploy", dest_path, "preparing")
            staging_path = self._unused_sibling(dest_path, "build")
            operation = store.transition(operation.operation_id, "staging", context={
                "staging_path": staging_path, "commit": commit_hash or "unknown",
            })
            os.mkdir(staging_path, mode=0o700)
            self._copy_deployment_source(source_path, staging_path)
            project_type = detect_project_type(staging_path)
            print(f"Deploying {project_type} project to {dest_path}...")

            result = run(
                f"chown -R {shlex.quote(self.deploy_user)}:{shlex.quote(self.deploy_group)} "
                f"{shlex.quote(staging_path)}",
                check=False,
            )
            if result.returncode != 0:
                raise RuntimeError(
                    f"Could not set release ownership to {self.deploy_user}:{self.deploy_group}"
                )
            result = run(
                f"chmod -R u=rwX,go=rX {shlex.quote(staging_path)}",
                check=False,
            )
            if result.returncode != 0:
                raise RuntimeError(f"Could not set release permissions for {dest_path}")

            if os.path.exists(dest_path):
                backup_path = self._unused_sibling(dest_path, "previous")
            identity = self._tree_identity(staging_path)
            assert identity is not None
            operation = store.transition(operation.operation_id, "activating", context={
                **operation.context, "backup_path": backup_path or "", "release_inode": identity[1],
            })
            candidate = identity
            self._activate_tree(staging_path, dest_path, backup_path)
            staging_path = ""
            activated = True
            release_displaced = bool(backup_path)

            operation = store.transition(operation.operation_id, "finalizing")
            fsync_tree(dest_path)
            save_deployment_metadata(dest_path, git_url, commit_hash)
            store.complete(operation.operation_id)
            operation = None
            if backup_path:
                try:
                    shutil.rmtree(backup_path)
                except OSError as exc:
                    print(f"  ⚠ Previous release cleanup failed at {backup_path}: {exc}")
                backup_path = None
            print(f"  ✓ Repository deployed to {dest_path}")
            return {
                'dest_path': dest_path,
                'domain': domain,
                'path': path,
                'project_type': project_type,
                'serve_path': get_project_root(dest_path, project_type),
                'needs_proxy': False,
                'backend_port': None,
            }
        except Exception as error:
            if operation is None:
                # Completion is the commit boundary. Output or cleanup errors
                # afterwards must not attempt to undo an already committed tree.
                raise
            if candidate is not None and not activated:
                activated, release_displaced, staging_path, backup_path = self._observe_activation(
                    candidate, staging_path, dest_path, backup_path)
            if not activated and not release_displaced:
                # A candidate that filled the disk would also prevent recording
                # this outcome, leaving a marker and no space for any release.
                self._discard_candidates(staging_path)
            recovery_errors: list[str] = []
            journal_error: Optional[Exception] = None
            try:
                if activated:
                    # Retain the rejected tree at a known recovery path until
                    # the old release has been restored successfully.
                    staging_path = self._unused_sibling(dest_path, "failed")
                    try:
                        operation = store.transition(operation.operation_id, "rolling-back", context={
                            **operation.context, "failed_path": staging_path, "backup_path": backup_path or "",
                        })
                    except Exception as exc:
                        journal_error = exc
                    rename_path_durable(dest_path, staging_path)
            except Exception as exc:
                recovery_errors.append(type(exc).__name__)
            try:
                if backup_path and os.path.exists(backup_path):
                    rename_path_durable(backup_path, dest_path)
                    backup_path = None
            except Exception as exc:
                recovery_errors.append(type(exc).__name__)
            if not recovery_errors and storage_exhausted(error, journal_error):
                # The previous release is back. Give up the rejected copy so
                # its space can record the outcome.
                self._discard_candidates(staging_path)
                if journal_error is not None:
                    try:
                        operation = store.transition(operation.operation_id, "rolling-back")
                        journal_error = None
                    except Exception as exc:
                        journal_error = exc
            if journal_error is not None:
                recovery_errors.append(type(journal_error).__name__)
            if recovery_errors:
                retain = True
                if operation is not None:
                    try:
                        store.transition(operation.operation_id, "recovery", status="recovery_required", context={
                            **operation.context, "error_type": type(error).__name__,
                            "errors": recovery_errors, "failed_path": staging_path,
                            "backup_path": backup_path or operation.context.get("backup_path", ""),
                        })
                    except Exception:
                        # The original marker still guards this operation even
                        # when storage cannot record a more detailed result.
                        pass
                raise RuntimeError(f"Static release recovery was incomplete; inspect {store.path}") from error
            if operation is not None:
                store.complete(operation.operation_id, outcome="rolled_back" if activated or release_displaced else "failed")
                operation = None
            raise
        finally:
            store.close()
            # An interruption retains staging and the marker for inspection.
            if not retain and operation is None:
                self._discard_candidates(staging_path)
    
    # ------------------------------------------------------------------
    # basaltwater.json manifest deploys
    # ------------------------------------------------------------------

    @staticmethod
    def _sanitize_user_part(text: str) -> str:
        """Reduce arbitrary text to a Linux user/unit-name-safe fragment."""
        safe = re.sub(r"[^a-z0-9_-]", "-", text.lower())
        return safe.strip("-_") or "x"

    def _service_identity(self, dest_path: str, component: Component) -> tuple[str, str]:
        """Return (systemd_unit_name, service_username) for a service component.

        Keyed by both the release dir name and the component name so it is unique
        across repos on one host (two repos can each have a component named
        'api'). The systemd unit name has no practical length limit; the Linux
        username is capped to a valid length, falling back to a short hash suffix
        when truncation is needed so it stays deterministic and collision-free.
        """
        app_name = os.path.basename(dest_path.rstrip("/"))
        base = f"app-{self._sanitize_user_part(app_name)}-{component.name}"
        unit_name = base
        if len(base) <= 31:
            username = base
        else:
            digest = hashlib.sha1(base.encode()).hexdigest()[:8]
            username = f"{base[:22].rstrip('-_')}-{digest}"
        return unit_name, username

    def _component_shared_dir(self, dest_path: str, component: Component) -> str:
        """basaltwater-managed persistent dir for a service component.

        Lives outside the release dir (under the same .basaltwater_shared root as
        application state) so it survives the release being replaced on each deploy.
        """
        app_name = os.path.basename(dest_path.rstrip("/"))
        return os.path.join(self._get_persistent_root(app_name), component.name)

    def _component_data_dir(self, dest_path: str, component: Component) -> str:
        return os.path.join(self._component_shared_dir(dest_path, component), "data")

    def _secure_component_shared_dir(self, component: Component, shared_dir: str) -> None:
        """Make a stable component boundary root-controlled before using children."""
        if os.path.islink(shared_dir):
            raise RuntimeError(
                f"Component '{component.name}': refusing symlinked shared directory: "
                f"{shared_dir}"
            )
        result = run(
            f"chown root:root {shlex.quote(shared_dir)} && chmod 0711 {shlex.quote(shared_dir)}",
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"Component '{component.name}': could not secure managed shared directory"
            )

    def _ensure_service_user(self, username: str) -> None:
        """Create a locked-down --system, nologin user for a service (idempotent)."""
        result = run(f"id {shlex.quote(username)}", check=False)
        if result.returncode == 0:
            return
        print(f"  Creating service user: {username}")
        result = run(
            f"useradd --system --no-create-home --shell /usr/sbin/nologin {shlex.quote(username)}",
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(f"Could not create service user {username}")

    def _build_identity(self, dest_path: str) -> str:
        return self._capped_identity("build", os.path.basename(dest_path.rstrip("/")))

    def _ensure_build_user(self, username: str) -> None:
        """Create the account and restore access to its private persistent home."""
        if not validate_username(username):
            raise ValueError(f"Invalid build username: {username}")
        home_dir = self._build_home(username)
        build_root = os.path.dirname(home_dir)
        state_root = os.path.dirname(build_root)
        for directory in (state_root, build_root, home_dir):
            validate_filesystem_path(directory)
            if os.path.realpath(directory) != directory:
                raise ValueError(f"Build directory cannot contain a symlink: {directory}")

        run(["mkdir", "-p", "--mode=0700", "--", state_root, build_root])
        run(["chown", "root:root", "--", build_root])
        run(["chmod", "0711", "--", build_root])
        result = run(f"id {shlex.quote(username)}", check=False, capture_output=True)
        if result.returncode != 0:
            result = run(
                "useradd --system --user-group --create-home "
                f"--home-dir {shlex.quote(home_dir)} --shell /usr/sbin/nologin {shlex.quote(username)}",
                check=False,
            )
            if result.returncode != 0:
                raise RuntimeError(f"Could not create build user {username}")

        run(["mkdir", "-p", "--mode=0700", "--", home_dir])
        run(["chown", f"{username}:{username}", "--", home_dir])
        run(["chmod", "0700", "--", home_dir])
        if shutil.which("setfacl") is None:
            run(["apt-get", "-o", "DPkg::Lock::Timeout=60", "install", "-y", "-qq", "acl"])
        # Runtime staging chmods the shared state parent to 0700, masking ACLs.
        # Restore traversal on every deploy without exposing sibling state.
        run(["setfacl", "-m", f"u:{username}:--x", "--", state_root])
        for permission in ("-x", "-w"):
            result = run(
                ["runuser", "-u", username, "--", "/usr/bin/test", permission, home_dir],
                check=False,
                capture_output=True,
            )
            if result.returncode != 0:
                error = self._get_command_error(result, "permission denied")
                raise RuntimeError(f"Build user {username} cannot access its home {home_dir}: {error}")

    @staticmethod
    def _build_home(username: str) -> str:
        return os.path.join("/var/lib/basaltwater/build-users", username)

    def _port_state_path(self, dest_path: str) -> str:
        app_name = os.path.basename(dest_path.rstrip("/"))
        return os.path.join(self._get_persistent_root(app_name), "manifest-ports.json")

    def _load_manifest_ports(self, dest_path: str) -> dict[str, int]:
        state_path = self._port_state_path(dest_path)
        payload = read_state_object(state_path, versioned=False)
        if payload is None:
            return {}
        if any(type(value) is not int or not 1024 <= value <= 65535 for value in payload.values()):
            raise StateReadError(state_path, "invalid saved service port")
        if len(set(payload.values())) != len(payload):
            raise StateReadError(state_path, "duplicate saved service ports")
        return payload

    def _save_manifest_ports(self, dest_path: str, manifest: Manifest) -> None:
        assignments = {
            component.name: component.port
            for component in manifest.components
            if component.is_service and component.port is not None
        }
        state_path = self._port_state_path(dest_path)
        self._ensure_dir(os.path.dirname(state_path))
        write_json_atomic(state_path, assignments, mode=0o600, sort_keys=True)

    def _resolve_manifest_ports(self, manifest: Manifest, dest_path: str) -> Manifest:
        stored = self._load_manifest_ports(dest_path)
        own_services = {
            self._service_identity(dest_path, component)[0]
            for component in manifest.components
            if component.is_service
        }
        unavailable = self._get_used_ports(exclude_services=own_services)
        reserved: set[int] = set()
        resolved: list[Component] = []
        for component in manifest.components:
            if not component.is_service:
                resolved.append(component)
                continue
            port = component.port
            if port is None:
                candidate = stored.get(component.name)
                if candidate is not None and candidate not in unavailable and candidate not in reserved:
                    port = candidate
                else:
                    port = self._find_free_port(8000, unavailable | reserved)
            elif port in unavailable or port in reserved:
                raise RuntimeError(
                    f"Component '{component.name}' cannot use port {port}; it is already assigned"
                )
            reserved.add(port)
            resolved.append(replace(component, port=port))
        return replace(manifest, components=resolved)

    def _app_unit_names(self, dest_path: str) -> set[str]:
        app_fragment = self._sanitize_user_part(os.path.basename(dest_path.rstrip("/")))
        prefix = f"app-{app_fragment}-"
        if not os.path.isdir(SYSTEMD_UNIT_DIR):
            return set()
        owned = set()
        for filename in os.listdir(SYSTEMD_UNIT_DIR):
            if not filename.startswith(prefix) or not filename.endswith('.service'):
                continue
            try:
                previous = snapshot_unit_file(os.path.join(SYSTEMD_UNIT_DIR, filename))
            except (OSError, ValueError, RuntimeError) as exc:
                raise RuntimeError(f"Could not snapshot managed service unit {filename}: {exc}") from exc
            if previous is not None and self._owns_service_unit(dest_path, previous['content']):
                owned.add(filename.removesuffix('.service'))
        return owned

    def _owns_service_unit(self, dest_path: str, content: str) -> bool:
        """Prove ownership from a managed unit's release or persistent paths."""
        settings = [line.strip() for line in content.splitlines()]
        if not any(line.startswith('Description=basaltwater.json service: ') for line in settings):
            return False
        release = os.path.abspath(dest_path)
        shared = os.path.abspath(self._get_persistent_root(os.path.basename(dest_path)))
        writable = [line.split('=', 1)[1] for line in settings if line.startswith('ReadWritePaths=')]
        if not writable:
            # Older generated services did not declare writable paths.
            writable = [line.split('=', 1)[1] for line in settings if line.startswith('WorkingDirectory=')]
        if not writable:
            return False
        try:
            paths = [path for value in writable for path in shlex.split(value)]
            return bool(paths) and all(
                os.path.isabs(path) and any(
                    os.path.commonpath((root, os.path.abspath(path))) == root
                    for root in (release, shared)
                )
                for path in paths
            )
        except ValueError:
            return False

    def _assert_manifest_unit_ownership(self, manifest: Manifest, dest_path: str) -> None:
        """Reject unit-name collisions before building or stopping services."""
        for component in manifest.components:
            if not component.is_service:
                continue
            unit_name = self._service_identity(dest_path, component)[0] + '.service'
            previous = snapshot_unit_file(os.path.join(SYSTEMD_UNIT_DIR, unit_name))
            if previous is not None and not self._owns_service_unit(dest_path, previous['content']):
                raise RuntimeError(
                    f"Service unit {unit_name} is not owned by this deployment; "
                    "choose another component name or deployment path"
                )
            self._assert_no_service_activators(unit_name.removesuffix('.service'))

    @staticmethod
    def _assert_no_service_activators(service_name: str) -> None:
        """Manifest services run directly; their operator-owned activators are unsupported."""
        for kind in ('timer', 'path', 'socket'):
            filename = f'{service_name}.{kind}'
            if os.path.lexists(os.path.join(SYSTEMD_UNIT_DIR, filename)):
                raise RuntimeError(
                    f"Service activator {filename} is not managed by manifest deployment; "
                    "stop and remove it or choose another service identity before deploying"
                )

    def _app_unit_snapshots(self, dest_path: str) -> dict[str, dict[str, Any]]:
        snapshots: dict[str, dict[str, Any]] = {}
        for service_name in sorted(self._app_unit_names(dest_path)):
            self._assert_no_service_activators(service_name)
            filename = f"{service_name}.service"
            try:
                previous = snapshot_unit_file(os.path.join(SYSTEMD_UNIT_DIR, filename))
                if previous is None:
                    raise RuntimeError("Unit disappeared during snapshot")
                if not self._owns_service_unit(dest_path, previous['content']):
                    raise RuntimeError("Unit ownership changed during snapshot")
                snapshots[service_name] = {"file": previous, "state": inspect_unit_state(filename)}
            except (OSError, ValueError, RuntimeError) as exc:
                raise RuntimeError(
                    f"Could not snapshot managed service unit {filename}: {exc}"
                ) from exc
        return snapshots

    def _restore_app_units(self, dest_path: str, snapshots: dict[str, dict[str, Any]]) -> None:
        """Restore unit files, permissions, enablement and prior running state."""
        errors: list[str] = []

        def attempt(label, action):
            try:
                action()
                return True
            except Exception as exc:
                errors.append(f"{label}: {exc}")
                return False

        current: set[str] = set()
        try:
            current = self._app_unit_names(dest_path)
        except Exception as exc:
            errors.append(f"Unit inventory: {exc}")
        for service_name in sorted(current - set(snapshots)):
            attempt(service_name, lambda name=service_name: cleanup_service(name))
        restored = []
        for service_name, previous in sorted(snapshots.items()):
            if attempt(service_name, lambda name=service_name, previous=previous: write_text_atomic(
                os.path.join(SYSTEMD_UNIT_DIR, f"{name}.service"), **previous["file"],
            )):
                restored.append(service_name)
        if attempt("Reload restored units", lambda: run("systemctl daemon-reload")):
            for service_name in restored:
                previous = snapshots[service_name]
                state = previous["state"]
                attempt(service_name, lambda name=service_name: run(self._unit_command(name, "disable")))
                if state["UnitFileState"] == "enabled":
                    attempt(service_name, lambda name=service_name: run(self._unit_command(name, "enable")))
                if state["UnitFileState"] == "enabled-runtime" or previous.get("also_runtime_enabled"):
                    attempt(service_name, lambda name=service_name: run(self._unit_command(name, "enable --runtime")))
                if state["ActiveState"] == "active":
                    attempt(service_name, lambda name=service_name: self._restart_app_units([name]))
                else:
                    attempt(service_name, lambda name=service_name: run(self._unit_command(name, "stop")))

                def verify(name=service_name, state=state):
                    actual = inspect_unit_state(f"{name}.service")
                    if ((actual["ActiveState"] == "active") != (state["ActiveState"] == "active")
                            or actual["UnitFileState"] != state["UnitFileState"]):
                        raise RuntimeError("Restored unit state did not match")
                attempt(service_name, verify)
        if errors:
            raise RuntimeError("Service unit recovery was incomplete: " + "; ".join(errors))

    @staticmethod
    def _unit_command(unit_name: str, action: str) -> str:
        return f"systemctl {action} {shlex.quote(unit_name)}.service"

    def _stop_app_unit(self, unit_name: str) -> bool:
        """Quiesce an active or retrying unit before touching its files or data."""
        state = inspect_unit_state(f"{unit_name}.service")
        if state["ActiveState"] in {"inactive", "failed"}:
            return False

        # is-active exits 3 during activating/auto-restart too. An explicit
        # stop cancels that pending restart before backup or release renames.
        result = run(
            self._unit_command(unit_name, "stop"),
            check=False,
            capture_output=True,
        )
        if result.returncode != 0:
            error = self._get_command_error(result, "systemctl stop failed")
            raise RuntimeError(f"Could not stop {unit_name}.service: {error}")
        state = inspect_unit_state(f"{unit_name}.service")
        if state["ActiveState"] not in {"inactive", "failed"}:
            raise RuntimeError(f"Unit remained active or restarting after stop: {unit_name}.service")
        return True

    def _restart_app_units(self, unit_names: Iterable[str]) -> None:
        """Restart units and verify every restored process is active."""

        errors: list[str] = []
        for unit_name in sorted(unit_names):
            try:
                result = run(
                    self._unit_command(unit_name, "restart"),
                    check=False,
                    capture_output=True,
                )
                if result.returncode != 0:
                    error = self._get_command_error(result, "systemctl restart failed")
                    errors.append(f"{unit_name}.service restart failed: {error}")
                    continue
                status = run(
                    self._unit_command(unit_name, "is-active --quiet"),
                    check=False,
                    capture_output=True,
                )
                if status.returncode != 0:
                    errors.append(f"{unit_name}.service is not active after restart")
            except Exception as exc:
                errors.append(f"{unit_name}.service recovery failed: {exc}")
        if errors:
            raise RuntimeError("; ".join(errors))

    def _backup_component_sqlite(
        self,
        component: Component,
        dest_path: str,
        deploy_domain: Optional[str],
    ) -> None:
        if not component.sqlite_backup:
            return
        context = self._service_context(component, dest_path, deploy_domain)
        shared_dir = context["shared_dir"]
        if not os.path.isdir(shared_dir):
            return
        self._secure_component_shared_dir(component, shared_dir)
        if os.path.islink(context["data_dir"]):
            raise RuntimeError(
                f"Component '{component.name}': refusing symlinked data directory: "
                f"{context['data_dir']}"
            )
        rendered_database_path = render_template(component.sqlite_backup, context)
        validate_filesystem_path(rendered_database_path, must_exist=False)
        database_path = os.path.realpath(rendered_database_path)
        managed_root = os.path.realpath(context["data_dir"])
        try:
            inside_managed_root = os.path.commonpath((database_path, managed_root)) == managed_root
        except ValueError:
            inside_managed_root = False
        if not inside_managed_root:
            raise RuntimeError(
                f"Component '{component.name}': sqlite_backup must resolve inside "
                f"its managed data directory: {managed_root}"
            )
        if not os.path.isfile(database_path):
            return
        backup_dir = os.path.join(shared_dir, "backups")
        if os.path.islink(backup_dir):
            raise RuntimeError(
                f"Component '{component.name}': refusing symlinked backup directory: "
                f"{backup_dir}"
            )
        self._ensure_dir(backup_dir)
        result = run(
            f"chown root:root {shlex.quote(backup_dir)}",
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"Component '{component.name}': could not secure SQLite backup ownership"
            )
        result = run(
            f"chmod 0700 {shlex.quote(backup_dir)}",
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"Component '{component.name}': could not secure SQLite backup permissions"
            )
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        backup_path = os.path.join(backup_dir, f"{component.name}_{stamp}.sqlite3")
        temporary_path = f"{backup_path}.tmp"
        temporary_created = False
        try:
            # Reserve the unpredictable temporary name without following a
            # pre-existing link left by a service from an older, less-isolated
            # deployment. SQLite can then safely reopen this regular file.
            temporary_fd = os.open(
                temporary_path,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
            )
            temporary_created = True
            os.close(temporary_fd)
            source = sqlite3.connect(f"{Path(database_path).as_uri()}?mode=ro", uri=True)
            try:
                target = sqlite3.connect(temporary_path)
                try:
                    source.backup(target)
                    integrity = target.execute("PRAGMA quick_check").fetchone()
                    if integrity != ("ok",):
                        detail = integrity[0] if integrity else "no result"
                        raise sqlite3.DatabaseError(
                            f"SQLite backup integrity check failed: {detail}"
                        )
                finally:
                    target.close()
            finally:
                source.close()
        except (OSError, sqlite3.Error):
            if temporary_created:
                try:
                    os.remove(temporary_path)
                except OSError:
                    pass
            raise
        os.chmod(temporary_path, 0o600)
        descriptor = os.open(temporary_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise ValueError(f"SQLite backup must be a regular file: {temporary_path}")
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        rename_path_durable(temporary_path, backup_path)
        backups = sorted(
            (
                os.path.join(backup_dir, name)
                for name in os.listdir(backup_dir)
                if name.startswith(f"{component.name}_") and name.endswith(".sqlite3")
                and os.path.join(backup_dir, name) != backup_path
            ),
            key=os.path.getmtime,
            reverse=True,
        )
        # Retain the new recovery point even if the clock moved backwards or
        # older archives have future mtimes.
        for old_backup in backups[component.backup_retention - 1:]:
            remove_file_durable(old_backup)
        print(f"  ✓ Backed up SQLite database to {backup_path}")

    @guarded_deployment
    def deploy_manifest(self, manifest: Manifest, source_path: str, domain: Optional[str],
                        path: str, git_url: str, commit_hash: Optional[str],
                        keep_source: bool = False) -> list[dict[str, Any]]:
        """Deploy every component of a `basaltwater.json` manifest.

        Returns one nginx "dep" descriptor per component. Components declare
        their own domains, so a single repo can serve a static apex site and a
        reverse-proxied API subdomain from one deploy. This always performs a
        full build; incremental skip (mirroring should_redeploy) is a future
        optimization, kept out for a small, auditable surface.
        """
        return self._deploy_manifest_common(
            manifest, source_path, domain, path, git_url, commit_hash,
            keep_source=keep_source,
        )

    @guarded_deployment
    def deploy_prebuilt(
        self,
        manifest: Manifest,
        artifact_path: str,
        build_request: object,
        artifact_sha256: str,
        domain: Optional[str],
        path: str,
        git_url: str,
        *,
        staging_root: str,
        target_platform: dict[str, str],
    ) -> list[dict[str, Any]]:
        """Verify and activate a prebuilt manifest artifact.

        Admission, caller identity, generation ordering, and runtime policy are
        the caller's responsibility. This method binds the artifact to the
        parsed build inputs and caller-observed target platform before it
        enters the shared deployment transaction.
        """
        job = parse_build_request(build_request)
        if not isinstance(manifest, Manifest) or not manifest.components:
            raise ValueError("Prebuilt deployment requires a manifest with components")
        if not isinstance(target_platform, dict) or target_platform != job["platform"]:
            raise ValueError("Build artifact platform does not match the observed target platform")
        if (not isinstance(artifact_sha256, str)
                or re.fullmatch(r"[0-9a-f]{64}", artifact_sha256) is None):
            raise ValueError("An expected artifact digest is required")

        manifest_inputs = [
            {
                "name": component.name,
                "type": component.type,
                "artifacts": artifact_paths(component),
                "commands": list(component.build),
                "env": dict(component.env),
            }
            for component in manifest.components
        ]
        if manifest_inputs != job["components"]:
            raise ValueError("Build request inputs do not match the manifest")

        verified_parent = self._validate_private_staging_root(staging_root)
        request_sha256 = request_digest(job)
        with tempfile.TemporaryDirectory(
            prefix="basaltw-verified-artifact-", dir=verified_parent,
        ) as verification_root:
            extracted_source = os.path.join(verification_root, "release")
            unpack_artifact(
                artifact_path, job, extracted_source,
                expected_sha256=artifact_sha256,
            )
            validate_prebuilt_runtime(
                manifest, extracted_source, platform=job["platform"],
            )
            self._validate_prebuilt_runtime_destination(
                self.get_deployment_path(domain, path, git_url),
            )
            return self._deploy_manifest_common(
                manifest, extracted_source, domain, path, git_url,
                job["source"]["revision"], keep_source=True,
                operation_context={
                    "artifact_request_id": job["request_id"],
                    "artifact_request_sha256": request_sha256,
                    "artifact_sha256": artifact_sha256,
                },
                build_on_target=False,
            )

    @staticmethod
    def _validate_prebuilt_runtime_destination(dest_path: str) -> None:
        """Ensure the final release prefix stays literal in generated ExecStart."""
        literal_paths = (dest_path, os.path.normpath(dest_path))
        if any(
            any(character in "%$'\"\\" or character.isspace() for character in value)
            for value in literal_paths
        ):
            raise ValueError(
                "Prebuilt runtime release path must remain literal in service commands"
            )

    @staticmethod
    def _validate_private_staging_root(staging_root: str) -> str:
        """Require an existing effective-UID-owned, mode-0700 staging parent."""
        validate_filesystem_path(staging_root, must_exist=True)
        root = os.path.abspath(staging_root)
        if os.path.realpath(root) != root:
            raise ValueError("Artifact staging root cannot contain symlinks")
        info = os.stat(root, follow_symlinks=False)
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o700):
            raise ValueError(
                "Artifact staging root must be a mode-0700 directory owned by the effective UID"
            )
        return root

    def _deploy_manifest_common(
        self,
        manifest: Manifest,
        source_path: str,
        domain: Optional[str],
        path: str,
        git_url: str,
        commit_hash: Optional[str],
        *,
        keep_source: bool = False,
        operation_context: Optional[dict[str, Any]] = None,
        build_on_target: bool = True,
    ) -> list[dict[str, Any]]:
        """Stage/build as requested, then run the shared manifest activation transaction."""
        if not manifest.components:
            if manifest.ci and not manifest.publishing:
                raise ValueError('This manifest contains CI workflows only; there are no deployment components')
            raise ValueError('This metadata-only manifest has no deployment components')
        dest_path = self.get_deployment_path(domain, path, git_url)
        self._validate_release_source(source_path, dest_path)
        parent_dir = os.path.dirname(dest_path)
        static_outputs = [
            component.output or "." for component in manifest.components
            if build_on_target and component.type == "static"
        ]
        if static_outputs:
            check_directory_path(os.path.abspath(parent_dir))
        self._check_manifest_runtime_bindings(manifest, dest_path)
        if parent_dir and not os.path.exists(parent_dir):
            os.makedirs(parent_dir, exist_ok=True)

        lock_handle = self._open_deployment_lock(dest_path)
        staging_path = ""
        workspace_path = ""
        backup_path: Optional[str] = None
        candidate: Optional[tuple[int, int]] = None
        activated = False
        release_displaced = False
        stopped_units: list[str] = []
        unit_snapshots: dict[str, dict[str, Any]] = {}
        desired_units: set[str] = set()
        previous_ports: Optional[dict[str, int]] = None
        ports_modified = False
        operation_store = OperationStateStore(
            os.path.join(
                self._get_persistent_root(os.path.basename(dest_path)),
                "manifest-operation.json",
            )
        )
        unit_snapshot_path = os.path.join(os.path.dirname(operation_store.path), "manifest-units.previous.json")
        operation: Optional[OperationRecord] = None
        try:
            operation = operation_store.begin(
                "manifest_deploy",
                dest_path,
                "preparing",
                context={"commit": commit_hash or "unknown", **(operation_context or {})},
            )
            self._assert_manifest_unit_ownership(manifest, dest_path)
            manifest = self._resolve_manifest_ports(manifest, dest_path)
            previous_ports = read_state_object(self._port_state_path(dest_path), versioned=False)
            self._validate_manifest_routes(manifest, domain)
            unit_snapshots = self._app_unit_snapshots(dest_path)
            print(f"Deploying manifest ({len(manifest.components)} component(s)) to {dest_path}...")
            build_user = self._build_identity(dest_path) if build_on_target else None
            if build_user is not None:
                self._ensure_build_user(build_user)
            write_json_atomic(unit_snapshot_path, unit_snapshots, mode=0o600)
            desired_units = {
                self._service_identity(dest_path, component)[0]
                for component in manifest.components
                if component.is_service
            }

            # Build beside the active release. A failed build therefore leaves
            # the currently served release in place and does not interrupt it.
            staging_path = self._unused_sibling(dest_path, "build")
            if static_outputs:
                workspace_path = self._unused_sibling(dest_path, "work")
            build_path = workspace_path or staging_path
            operation = operation_store.transition(
                operation.operation_id,
                "building" if build_on_target else "staging",
                context={
                    **operation.context,
                    "commit": commit_hash or "unknown",
                    "staging_path": staging_path,
                    **({"workspace_path": workspace_path} if workspace_path else {}),
                    "unit_snapshot_path": unit_snapshot_path,
                    "previous_ports": previous_ports,
                },
            )
            for directory in filter(None, (staging_path, workspace_path)):
                os.mkdir(directory, mode=0o700)
            if build_on_target:
                self._copy_deployment_source(source_path, build_path)
                print(f"  ✓ Copied source to {build_path}")
            else:
                # This is an exclusively owned tree from unpack_artifact. The
                # journal already records its staging path before the move.
                try:
                    rename_path_durable(source_path, build_path)
                except OSError as exc:
                    if exc.errno != errno.EXDEV or not os.path.isdir(source_path):
                        raise
                    self._copy_deployment_source(source_path, build_path)
                print(f"  ✓ Staged verified artifact at {build_path}")

            if build_user is not None:
                # Build as an application-specific non-root identity.
                result = run(
                    f"chown -R {shlex.quote(build_user)}:{shlex.quote(build_user)} {shlex.quote(build_path)}",
                    check=False,
                )
                if result.returncode != 0:
                    raise RuntimeError(f"Could not assign staging tree to build user {build_user}")

                self._prepare_build_toolchain(build_path, build_user, manifest.build_runtimes)

                # Build every component before touching the active release.
                for component in manifest.components:
                    component_domain = self._component_domain(component, domain)
                    print(f"  Component '{component.name}' ({component.type}) → {component_domain}{component.path}")
                    self._run_component_build(component, build_path, build_user, manifest.build_runtimes)

            if workspace_path:
                snapshot_static_release(workspace_path, staging_path, static_outputs)
            self._validate_manifest_artifacts(manifest, staging_path)
            if workspace_path:
                # Only the selected outputs are activated. Free sources and
                # build dependencies before services need the space.
                self._discard_candidates(workspace_path)
            # Finish permissions on the candidate before publishing its Nginx
            # paths. Services write their persistent state outside this tree.
            result = run(
                f"chown -R --no-dereference {shlex.quote(self.deploy_user)}:{shlex.quote(self.deploy_group)} "
                f"{shlex.quote(staging_path)}", check=False,
            )
            if result.returncode != 0:
                raise RuntimeError(
                    f"Could not set release ownership to {self.deploy_user}:{self.deploy_group}"
                )
            result = run(f"chmod -R u=rwX,go=rX {shlex.quote(staging_path)}", check=False)
            if result.returncode != 0:
                raise RuntimeError(f"Could not set release permissions for {dest_path}")

            # Switch this marker along with the tree. Existing managed proxies
            # see it before the first service can start. A rollback restores
            # the previous tree without needing a second Nginx transaction.
            check_services = any(component.is_service for component in manifest.components)
            if check_services:
                with directory_fd(staging_path) as directory:
                    create_file_durable(PENDING_SERVICE_CHECKS, b"", dir_fd=directory, mode=0o644)

            # Builds may take a long time. Refuse revoked bindings before
            # stopping any old service or replacing the working release.
            self._check_manifest_runtime_bindings(manifest, dest_path)
            self._validate_release_destination(dest_path)

            if os.path.exists(dest_path):
                backup_path = self._unused_sibling(dest_path, "previous")
            identity = self._tree_identity(staging_path)
            assert identity is not None
            operation = operation_store.transition(
                operation.operation_id,
                "activating",
                context={
                    **{key: value for key, value in operation.context.items() if key != "workspace_path"},
                    "commit": commit_hash or "unknown",
                    "staging_path": staging_path,
                    "backup_path": backup_path or "",
                    "release_inode": identity[1],
                    "units": sorted(unit_snapshots),
                    "desired_units": sorted(desired_units),
                },
            )

            # Quiesce the old application before a privileged database open so
            # it cannot race path validation by replacing a database entry.
            for unit_name in sorted(unit_snapshots):
                try:
                    if self._stop_app_unit(unit_name):
                        stopped_units.append(unit_name)
                except Exception:
                    # A failed stop or status check can leave the unit's state
                    # uncertain. Reconcile it against the unchanged release.
                    stopped_units.append(unit_name)
                    raise

            for component in manifest.components:
                if component.is_service:
                    self._backup_component_sqlite(component, dest_path, domain)

            candidate = identity
            self._activate_tree(staging_path, dest_path, backup_path)
            staging_path = ""
            activated = True
            release_displaced = bool(backup_path)
            operation = operation_store.transition(
                operation.operation_id,
                "verifying",
                context={
                    **operation.context,
                    "commit": commit_hash or "unknown",
                    "backup_path": backup_path or "",
                    "units": sorted(desired_units),
                },
            )

            print(f"  ✓ Activated release at {dest_path}")

            # Describe the activated release for nginx.
            deps: list[dict[str, Any]] = [
                self._component_dep(component, dest_path, domain)
                for component in manifest.components
                if component.is_static or component.reverse_proxy
            ]

            # Start services after the release tree is readable so they can exec.
            for component in manifest.components:
                if component.is_service:
                    self._install_service_component(component, dest_path, domain)

            def record_additional_runtime(unit_name: str) -> None:
                # Nested removal can finish before the deployment commits.
                service_name = unit_name.removesuffix(".service")
                if service_name not in unit_snapshots:
                    raise RuntimeError(f"Cannot restore additional enablement for unsnapshotted unit {unit_name}")
                unit_snapshots[service_name]["also_runtime_enabled"] = True
                write_json_atomic(unit_snapshot_path, unit_snapshots, mode=0o600)

            for stale_unit in sorted(set(unit_snapshots) - desired_units):
                cleanup_service(stale_unit, record_additional_runtime=record_additional_runtime)

            fsync_tree(dest_path)
            ports_modified = True
            self._save_manifest_ports(dest_path, manifest)
            save_deployment_metadata(dest_path, git_url, commit_hash)
            if check_services and not remove_file_durable(os.path.join(dest_path, PENDING_SERVICE_CHECKS)):
                raise RuntimeError("Service verification marker disappeared before activation")
            operation_store.complete(operation.operation_id)
            operation = None
            if build_on_target and not keep_source and os.path.exists(source_path):
                try:
                    shutil.rmtree(source_path)
                except OSError as exc:
                    print(f"  ⚠ Source cleanup failed at {source_path}: {exc}")
            if backup_path:
                try:
                    shutil.rmtree(backup_path)
                except OSError as exc:
                    print(f"  ⚠ Previous release cleanup failed at {backup_path}: {exc}")
                backup_path = None
            print(f"  ✓ Manifest deployed to {dest_path}")
            return deps
        except Exception as deployment_error:
            if operation is None:
                raise
            # Only infer an effect after the swap began, never from a staging
            # or reservation error.
            if candidate is not None and not activated:
                activated, release_displaced, staging_path, backup_path = self._observe_activation(
                    candidate, staging_path, dest_path, backup_path)
            if not activated and not release_displaced:
                # Free the unused candidate before journaling. Otherwise a build
                # that filled the disk also blocks recovery and later releases.
                self._discard_candidates(staging_path, workspace_path)
            rollback_errors: list[str] = []
            if isinstance(deployment_error, UnitRecoveryError):
                rollback_errors.append(str(deployment_error))
            failed_path = ""
            journal_error: Optional[Exception] = None
            try:
                operation = operation_store.transition(operation.operation_id, "rolling-back")
            except Exception as exc:
                journal_error = exc
            if activated or release_displaced:
                for unit_name in sorted(desired_units if activated else set()):
                    try:
                        self._stop_app_unit(unit_name)
                    except Exception as exc:
                        rollback_errors.append(str(exc))
                failed_path = self._unused_sibling(dest_path, "failed")

                def record_failed_path() -> Optional[Exception]:
                    nonlocal operation
                    try:
                        operation = operation_store.transition(operation.operation_id, "rolling-back", context={
                            **operation.context, "failed_path": failed_path, "backup_path": backup_path or "",
                        })
                    except Exception as exc:
                        return exc
                    return None

                journal_error = record_failed_path()
                try:
                    if os.path.exists(dest_path):
                        rename_path_durable(dest_path, failed_path)
                except Exception as exc:
                    rollback_errors.append(str(exc))
                try:
                    if backup_path and os.path.exists(backup_path):
                        rename_path_durable(backup_path, dest_path)
                        backup_path = None
                except Exception as exc:
                    rollback_errors.append(str(exc))
                if not rollback_errors and storage_exhausted(deployment_error, journal_error):
                    # The previous tree is back and new units are stopped. Give
                    # up the rejected copy so units, ports and the outcome fit.
                    self._discard_candidates(failed_path, staging_path)
                    if journal_error is not None:
                        journal_error = record_failed_path()
                # A sync failure can follow a successful tree restoration.
                # Recover services against that tree even if its sync failed,
                # but never restart old units against an unrestored new tree.
                if not backup_path or not os.path.exists(backup_path):
                    try:
                        if unit_snapshots and not os.path.isdir(dest_path):
                            raise RuntimeError("Previous release is missing; cannot restore services")
                        self._restore_app_units(dest_path, unit_snapshots)
                    except Exception as exc:
                        rollback_errors.append(str(exc))
            elif stopped_units:
                for unit_name in stopped_units:
                    try:
                        if unit_snapshots[unit_name]["state"]["ActiveState"] == "active":
                            self._restart_app_units([unit_name])
                        else:
                            self._stop_app_unit(unit_name)
                    except Exception as exc:
                        rollback_errors.append(str(exc))
            if ports_modified:
                try:
                    if previous_ports is None:
                        remove_file_durable(self._port_state_path(dest_path))
                    else:
                        write_json_atomic(self._port_state_path(dest_path), previous_ports, mode=0o600, sort_keys=True)
                except Exception as exc:
                    rollback_errors.append(str(exc))
            if journal_error is not None:
                rollback_errors.append(str(journal_error))
            if rollback_errors:
                if operation is not None:
                    try:
                        operation_store.transition(
                            operation.operation_id,
                            "recovery",
                            status="recovery_required",
                            context={
                                **operation.context,
                                "backup_path": backup_path or "",
                                "failed_path": failed_path,
                                "errors": rollback_errors,
                                "units": sorted(set(unit_snapshots) | desired_units),
                            },
                        )
                    except Exception:
                        pass  # Retain the original guard if persistence is unavailable.
                raise RuntimeError(
                    "Deployment failed and service recovery was incomplete: "
                    + "; ".join(rollback_errors)
                ) from deployment_error
            if operation is not None:
                operation_store.complete(operation.operation_id, outcome="rolled_back" if activated or release_displaced or stopped_units else "failed")
                operation = None
            if failed_path:
                shutil.rmtree(failed_path, ignore_errors=True)
            if activated or release_displaced:
                print("  ✓ Restored previous release after failed activation")
            raise
        finally:
            try:
                if operation is None:
                    self._discard_candidates(staging_path, workspace_path)
            finally:
                operation_store.close()
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
                lock_handle.close()

    def _run_component_build(
        self,
        component: Component,
        dest_path: str,
        build_user: Optional[str] = None,
        build_runtimes: Optional[list[str]] = None,
    ) -> None:
        """Run build commands as the application-specific build account."""
        if not component.build:
            return
        for command in component.build:
            print(f"    build: {command}")
            build_home = self._build_home(build_user or self.deploy_user)
            path_entries = [os.path.join(build_home, ".local", "bin"), "/usr/local/go/bin"]
            shell_parts = [
                f"export PATH={shlex.quote(':'.join(path_entries))}:$PATH",
            ]
            nvm_dir = os.path.join(build_home, ".nvm")
            use_node = ("node" in build_runtimes if build_runtimes is not None else
                        os.path.isfile(os.path.join(nvm_dir, "nvm.sh"))
                        or self._source_has_marker(dest_path, {"package.json", ".node-version", ".nvmrc"}))
            shell_parts.append(f"cd {shlex.quote(dest_path)}")
            shell_parts.extend(f"export {key}={shlex.quote(value)}" for key, value in component.env.items())
            if use_node:
                shell_parts.append(f"export NVM_DIR={shlex.quote(nvm_dir)}")
                shell_parts.append(node_build_command(command, dest_path, self._node_cli()))
            else:
                shell_parts.append(command)
            build_shell = " && ".join(shell_parts)
            result = run(
                f"runuser -u {shlex.quote(build_user or self.deploy_user)} -- "
                f"env {shlex.join(USER_SHELL_ENV_OPTIONS)} "
                f"HOME={shlex.quote(build_home)} /bin/bash -lc {shlex.quote(build_shell)}",
                check=False,
                capture_output=True,
            )
            if result.returncode != 0:
                error = self._get_command_error(result, "build command failed")
                raise RuntimeError(f"Component '{component.name}' build failed: {error}")

    @staticmethod
    def _node_cli() -> list[str]:
        """Use the trusted installed CLI, independent of the project's Python path."""
        return node_cli()

    def _run_build_node_cli(self, build_user: str, arguments: list[str]):
        build_home = self._build_home(build_user)
        return run(
            f"runuser -u {shlex.quote(build_user)} -- "
            f"env {shlex.join(USER_SHELL_ENV_OPTIONS)} "
            f"HOME={shlex.quote(build_home)} NVM_DIR={shlex.quote(os.path.join(build_home, '.nvm'))} "
            + shlex.join([*self._node_cli(), *arguments]),
            check=False, capture_output=True, cwd=build_home,
        )

    def _prepare_build_toolchain(
        self, source_path: str, build_user: str,
        build_runtimes: Optional[list[str]] = None,
    ) -> None:
        """Provision repository-declared user-scoped build tools once per app."""
        build_home = self._build_home(build_user)
        restore_marker = build_node_restore_marker(build_home)
        restore_node = os.path.lexists(restore_marker)
        needs_node = (
            restore_node or self._source_has_marker(source_path, {"package.json"})
            if build_runtimes is None else "node" in build_runtimes
        )
        if needs_node:
            # The initializer recognizes these conventional frontend layouts.
            # Provision their pins too, rather than silently using the API's
            # runtime or failing later when a nested hook selects its version.
            node_projects = [source_path]
            node_projects.extend(
                os.path.join(source_path, name)
                for name in ('frontend', 'client', 'web')
                if os.path.isfile(os.path.join(source_path, name, 'package.json'))
            )
            targets = []
            for project_path in node_projects:
                result = self._run_build_node_cli(build_user, ["resolve", "--project", project_path])
                target = (result.stdout or "").strip()
                if result.returncode != 0 or not is_supported_node(target):
                    error = self._get_command_error(result, "no policy-allowed exact Node target")
                    raise RuntimeError(f"Node.js version resolution failed for {build_user} in {project_path}: {error}")
                targets.append((project_path, target))
            # All project pins/engines are checked before any tool installation.
            nvm_script = os.path.join(build_home, ".nvm", "nvm.sh")
            if restore_node or not os.path.isfile(nvm_script):
                from common.common_steps import install_node_for_user

                install_node_for_user(build_user, build_home)
            if not os.path.isfile(nvm_script):
                raise RuntimeError(f"Node.js toolchain setup failed for {build_user}")
            for project_path, target in targets:
                result = self._run_build_node_cli(build_user, [
                    "install", "--project", project_path, "--version", target,
                ])
                if result.returncode != 0:
                    error = self._get_command_error(result, "managed Node install failed")
                    raise RuntimeError(f"Node.js version setup failed for {build_user} in {project_path}: {error}")
            if restore_node:
                remove_file_durable(restore_marker)

        needs_python = self._source_has_marker(
            source_path,
            {"pyproject.toml", "requirements.txt", "uv.lock"},
        ) if build_runtimes is None else "python" in build_runtimes
        if needs_python:
            uv_path = os.path.join(build_home, ".local", "bin", "uv")
            if not os.path.isfile(uv_path):
                from common.common_steps import install_or_update_uv

                if not install_or_update_uv(build_home, username=build_user):
                    raise RuntimeError(f"uv toolchain setup failed for {build_user}")

    @staticmethod
    def _source_has_marker(source_path: str, markers: set[str]) -> bool:
        return source_has_marker(source_path, markers)

    @staticmethod
    def _validate_manifest_artifacts(manifest: Manifest, staging_path: str) -> None:
        """Reject incomplete builds before stopping the active application."""
        for component in manifest.components:
            if component.is_static:
                output_path = os.path.join(staging_path, component.output or "")
                if component.type == "static":
                    # Match the normalized path used by the serving descriptor.
                    output_path = os.path.normpath(output_path)
                if not os.path.isdir(output_path):
                    raise RuntimeError(
                        f"Component '{component.name}': static output not found after build: "
                        f"{output_path}"
                    )
                if component.type == "godot-web":
                    from lib.godot_deploy import validate_godot_export
                    validate_godot_export(output_path, staging_path)
                continue
            if not component.binary:
                continue
            binary_path = os.path.join(staging_path, component.binary)
            if not os.path.isfile(binary_path):
                raise RuntimeError(
                    f"Component '{component.name}': binary not found after build: {binary_path}"
                )
            if not os.access(binary_path, os.X_OK):
                raise RuntimeError(
                    f"Component '{component.name}': binary is not executable: {binary_path}"
                )

    def _component_domain(self, component: Component, deploy_domain: Optional[str]) -> str:
        if not has_placeholder(component.domain):
            return component.domain
        if not deploy_domain:
            raise RuntimeError(
                f"Component '{component.name}' domain uses {{domain}}, but no deploy domain was provided"
            )
        return render_template(component.domain, {'domain': deploy_domain})

    def _validate_manifest_routes(
        self,
        manifest: Manifest,
        deploy_domain: Optional[str],
    ) -> None:
        """Reject components that would generate the same Nginx location."""
        routes: dict[tuple[str, str], str] = {}
        for component in manifest.components:
            if component.is_service and not component.reverse_proxy:
                continue
            route = (self._component_domain(component, deploy_domain), component.path.rstrip("/") or "/")
            previous = routes.get(route)
            if previous:
                raise RuntimeError(
                    f"Components '{previous}' and '{component.name}' both declare "
                    f"{route[0]}{route[1]}"
                )
            routes[route] = component.name

    def _component_dep(self, component: Component, dest_path: str,
                       deploy_domain: Optional[str] = None) -> dict[str, Any]:
        """Translate a component into an nginx deployment descriptor."""
        component_domain = self._component_domain(component, deploy_domain)
        dep: dict[str, Any] = {
            'dest_path': dest_path,
            'domain': component_domain,
            'path': component.path,
        }
        if component.is_static:
            serve_path = os.path.normpath(os.path.join(dest_path, component.output or ""))
            dep.update(
                project_type=component.type,
                needs_proxy=False,
                serve_path=serve_path,
                backend_port=None,
            )
            if component.type == "static":
                dep["spa"] = component.spa
            return dep
        # service: nginx reverse-proxies the component's domain to its loopback port
        dep.update(
            project_type='service',
            needs_proxy=True,
            serve_path=dest_path,
            backend_port=component.port,
            proxy_port=component.port,
            preserve_path=True,
        )
        return dep

    def _service_context(self, component: Component, dest_path: str,
                         deploy_domain: Optional[str] = None) -> dict[str, str]:
        """Build the deploy-time {{...}} substitution context for a service.

        Variables are resolved in dependency order (binary, then working_dir,
        then env_file) so later fields can reference earlier values.
        """
        unit_name, username = self._service_identity(dest_path, component)
        context: dict[str, str] = {
            'release_dir': dest_path,
            'base_dir': self.base_dir,
            'name': component.name,
            'service_name': unit_name,
            'domain': self._component_domain(component, deploy_domain),
            'path': component.path,
            # For a service, the user is its own dedicated, isolated identity.
            'web_user': username,
            'web_group': username,
            'port': str(component.port) if component.port is not None else '',
            'shared_dir': self._component_shared_dir(dest_path, component),
            'data_dir': self._component_data_dir(dest_path, component),
        }
        if component.binary:
            resolved = render_template(component.binary, context)
            context['binary'] = os.path.normpath(os.path.join(dest_path, resolved))
        context['working_dir'] = self._resolve_working_dir(component, dest_path, context)
        if component.env_file:
            context['env_file'] = render_template(component.env_file, context)
        return context

    def _resolve_working_dir(self, component: Component, dest_path: str,
                             context: dict[str, str]) -> str:
        working_dir = component.working_dir
        if not working_dir:
            return dest_path
        working_dir = render_template(working_dir, context)
        if os.path.isabs(working_dir):
            return working_dir
        return os.path.normpath(os.path.join(dest_path, working_dir))

    @staticmethod
    def _check_manifest_runtime_bindings(manifest: Manifest, dest_path: str) -> None:
        for component in manifest.components:
            if component.runtime_binding is not None:
                if not component.is_service or component.env_file is not None:
                    raise ValueError("Runtime bindings require a service without env_file")
                resolve_runtime_binding(component.runtime_binding,
                                        deployment_root=dest_path, component=component.name)

    def _install_service_component(self, component: Component, dest_path: str,
                                   deploy_domain: Optional[str] = None) -> None:
        context = self._service_context(component, dest_path, deploy_domain)
        runtime_env = {
            key: render_template(value, context)
            for key, value in component.runtime_env.items()
        }
        username = context['web_user']
        service_name = context['service_name']

        # Verify the built artifact exists before wiring a unit around it.
        if component.binary:
            binary_path = context['binary']
            if not os.path.exists(binary_path):
                raise RuntimeError(
                    f"Component '{component.name}': binary not found after build: {binary_path}"
                )

        # The service owns only data_dir. shared_dir remains root-controlled so
        # sibling infrastructure state such as backups cannot be changed by the
        # application process.
        self._ensure_service_user(username)
        data_dir = context['data_dir']
        shared_dir = context['shared_dir']
        self._ensure_dir(shared_dir)
        self._secure_component_shared_dir(component, shared_dir)
        if os.path.islink(data_dir):
            raise RuntimeError(
                f"Component '{component.name}': refusing symlinked data directory: {data_dir}"
            )
        self._ensure_dir(data_dir)
        result = run(
            f"chown {shlex.quote(username)}:{shlex.quote(username)} {shlex.quote(data_dir)}",
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(f"Could not set managed data ownership for {component.name}")
        result = run(
            f"chmod 0750 {shlex.quote(data_dir)}",
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(f"Could not set managed data permissions for {component.name}")

        env_file = context.get('env_file')
        if env_file:
            validate_filesystem_path(env_file, must_exist=False)
            env_file = os.path.realpath(env_file)
            env_parent = os.path.dirname(env_file)
            safe_env_file = run(
                f"runuser -u {shlex.quote(username)} -- test -r {shlex.quote(env_file)} && "
                f"! runuser -u {shlex.quote(username)} -- test -w {shlex.quote(env_file)} && "
                f"! runuser -u {shlex.quote(username)} -- test -w {shlex.quote(env_parent)}",
                check=False,
            )
            if safe_env_file.returncode != 0:
                raise RuntimeError(
                    f"Component '{component.name}': env_file must be readable but not "
                    f"writable by service user {username}, and its directory must not "
                    f"be writable by that user: {env_file}"
                )

        if component.runtime_binding is not None:
            if component.env_file is not None:
                raise ValueError("runtime_binding and env_file are mutually exclusive")
            env_file = resolve_runtime_binding(component.runtime_binding,
                                               deployment_root=dest_path, component=component.name)

        exec_start = render_template(component.exec, context) if component.exec else context['binary']
        create_managed_service(
            service_name,
            exec_start,
            context['working_dir'],
            username,
            username,
            env_file=env_file,
            description=f"basaltwater.json service: {component.name}",
            runtime_env=runtime_env,
            writable_paths=[data_dir],
        )

        if component.health:
            self._poll_health(component)
        if component.release_check:
            run_release_check(service_name, render_template(component.release_check, context),
                              context['working_dir'], username, runtime_env)
            print(f"  ✓ Release check passed for '{component.name}'")

    def _poll_health(
        self,
        component: Component,
        timeout: float = 30.0,
        delay: float = 1.0,
    ) -> None:
        """Poll a service's health endpoint until it answers, then return.

        Only a 2xx response accepts the release. A persistent failure aborts
        activation so the caller can restore the previous release. A monotonic
        deadline bounds slow connection attempts as well as retry delays.
        """
        import time
        import urllib.error
        import urllib.request

        url = f"http://127.0.0.1:{component.port}{component.health}"
        request = urllib.request.Request(url, headers={"X-Real-IP": "127.0.0.1"})
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                with open_loopback(request, timeout=min(3.0, remaining)) as resp:
                    if 200 <= resp.status < 300:
                        print(f"  ✓ Health check passed for '{component.name}' ({url} → {resp.status})")
                        return
            except urllib.error.HTTPError:
                pass
            except (urllib.error.URLError, OSError):
                pass
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(delay, remaining))
        raise RuntimeError(
            f"Health check for '{component.name}' did not pass within {timeout:g} seconds ({url})"
        )

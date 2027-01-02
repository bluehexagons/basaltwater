#!/usr/bin/env python3

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import socket
import sys
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, nullcontext

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from lib.arg_parser import create_setup_argument_parser
from lib.admin_status import JOB_ID_ENV, valid_job_id
from lib.config import SetupConfig
from lib.homebox_config import validate_homebox_settings
from lib.kiosk_config import validate_kiosk_settings
from lib.github_runner_config import PAYLOAD_NAME as RUNNER_PAYLOAD_NAME
from lib.display import print_setup_summary
from lib.machine_state import (
    PERSISTENT_SETUP_CONFIG_FILE as SETUP_CONFIG_FILE,
    STATE_DIR,
    can_manage_system_services,
    machine_type_context,
    resolve_machine_type,
    save_machine_state,
    save_setup_config,
)
from lib.notifications import (
    DeliveryIssue,
    WebhookFailure,
    format_delivery_issue,
    parse_notification_args,
    send_setup_notification,
    webhook_failure_guidance,
)
from lib.operation_state import OperationRecord, OperationStateStore
from lib.package_update_errors import deferred_updates
from lib.remote_utils import detect_os, is_dry_run, set_dry_run
from lib.security_activity import record_setup_activity
from lib.setup_report import SetupReport, get_setup_report
from lib.storage_routines import validate_configured_storage_specs
from lib.setup_rules.agent_git import validate_agent_repositories, validate_agent_git_settings
from lib.setup_rules.desktop import (
    validate_blender_profile,
    validate_browser_automation_settings,
    validate_rdp_settings,
)
from lib.setup_rules.gogs import validate_gogs_settings
from lib.setup_rules.network import validate_network_setup_settings
from lib.setup_rules.storage import (
    validate_samba_share_credentials,
    validate_samba_share_specs,
    validate_smb_mount_specs,
)
from lib.setup_rules.virtual_machines import validate_swap_settings, validate_vm_storage_settings
from lib.setup_rules.web_access import validate_web_interface_settings
from lib.validators import validate_username
from lib.progress import progress_bar
from lib.project_manifest import load_manifest
from lib.system_types import get_steps_for_system_type
from lib.deploy_utils import extract_repo_name, repository_stage_name
from typing import Optional
from lib.types import StepFunc
from lib.maintenance_systemd import batch_maintenance_timers, flush_maintenance_timers
from lib.managed_storage import guarded_setup

# Flush batched maintenance timers before steps that inspect installed timer
# units, start services reading timer status, or finalize setup state.
_MAINTENANCE_TIMER_FLUSH_BEFORE_STEPS = frozenset({
    ("common.web_panel_steps", "configure_web_panel"),
    ("common.maintenance_agent_steps", "configure_maintenance_agent"),
    ("common.live_check_steps", "configure_live_check"),
    ("remote_setup", "_save_setup_state"),
})


REMOTE_AGENT_PAYLOAD_DIR = "/opt/basaltwater/agent_payload"
REMOTE_DEVICE_PAIRING_PAYLOAD_DIR = "/opt/basaltwater/device_pairing_payload"
REMOTE_WEB_PANEL_PAYLOAD_DIR = "/opt/basaltwater/web_panel_payload"
REMOTE_HEADSCALE_DNS_PAYLOAD_DIR = "/opt/basaltwater/headscale_dns_payload"
SETUP_OPERATION_FILE = os.path.join(STATE_DIR, "setup-operation.json")
_active_setup_operation: Optional[tuple[OperationStateStore, OperationRecord]] = None
_completed_setup_store: Optional[OperationStateStore] = None


def _record_security_setup_activity(record: OperationRecord, status: str) -> None:
    """Keep notification bookkeeping from changing the setup outcome."""
    try:
        record_setup_activity(record, status)
    except (OSError, ValueError) as exc:
        print(
            f"Warning: Could not record the managed setup audit window: {exc}",
            file=sys.stderr,
        )


def _begin_setup_operation(config: SetupConfig, *, expected_revision: str | None = None) -> None:
    global _active_setup_operation
    store = OperationStateStore(SETUP_OPERATION_FILE)
    context = {
        "machine_type": config.machine_type,
        "system_type": config.system_type,
        "username": config.username,
        "setup_stage": "pre_steps",
    }
    job_id = os.environ.get(JOB_ID_ENV)
    if valid_job_id(job_id):
        context["maintenance_job_id"] = job_id
    try:
        if expected_revision is not None:
            from lib.refresh import saved_setup_revision

            store.acquire()
            if not re.fullmatch(r"[a-f0-9]{64}", expected_revision):
                raise ValueError("Invalid saved setup revision")
            if saved_setup_revision(SETUP_CONFIG_FILE) != expected_revision:
                raise ValueError("Saved setup changed during refresh; rerun refresh to use the current configuration")
        existing = store.load()
        matching_recovery = bool(
            existing is not None
            and existing.operation_type == "target_setup"
            and existing.resource == config.system_type
            and existing.status == "recovery_required"
            and existing.context.get("machine_type") == config.machine_type
            and existing.context.get("system_type") == config.system_type
            and existing.context.get("username") == config.username
        )
        if matching_recovery and existing is not None:
            prior_attempts = existing.context.get("recovery_attempt", 0)
            recovery_attempt = (
                prior_attempts + 1
                if isinstance(prior_attempts, int) and not isinstance(prior_attempts, bool)
                else 1
            )
            prior_step = existing.context.get("step")
            print(
                f"  ⚠ Resuming interrupted setup operation {existing.operation_id}"
                + (f" after incomplete step {prior_step!r}" if isinstance(prior_step, str) else "")
                + "; rerunning the idempotent setup plan"
            )
            record = store.transition(
                existing.operation_id,
                "applying",
                expected_record=existing,
                context={
                    **context,
                    "recovery_attempt": recovery_attempt,
                    "recovered_from": {
                        "error_type": existing.context.get("error_type"),
                        "phase": existing.phase,
                        "step": prior_step,
                    },
                },
            )
        else:
            record = store.begin(
                "target_setup",
                config.system_type,
                "applying",
                context=context,
            )
        _active_setup_operation = (store, record)
        _record_security_setup_activity(record, "in_progress")
    except BaseException:
        store.close()
        raise


def _transition_setup_operation(phase: str, context: dict[str, object]) -> None:
    global _active_setup_operation
    if _active_setup_operation is None:
        return
    store, record = _active_setup_operation
    context = dict(context)
    if valid_job_id(record.context.get("maintenance_job_id")):
        context["maintenance_job_id"] = record.context["maintenance_job_id"]
    context["setup_stage"] = "steps" if "step_index" in context else record.context.get("setup_stage", "pre_steps")
    updated = store.transition(record.operation_id, phase, context=context)
    _active_setup_operation = (store, updated)


def _complete_setup_operation() -> None:
    global _active_setup_operation, _completed_setup_store
    if _active_setup_operation is None:
        return
    store, record = _active_setup_operation
    store.complete(record.operation_id, keep_ownership=True)
    # Clearing the durable marker records successful application, but an older
    # T3 completion must still be excluded during notifications and cleanup.
    _completed_setup_store = store
    _active_setup_operation = None
    _record_security_setup_activity(record, "succeeded")


def _record_setup_failure(error: Exception) -> None:
    global _active_setup_operation
    if _active_setup_operation is None:
        return
    store, record = _active_setup_operation
    updated = store.transition(
        record.operation_id,
        "recovery",
        status="recovery_required",
        context={**record.context, "error_type": type(error).__name__},
    )
    _record_security_setup_activity(updated, "failed")
    _active_setup_operation = (store, updated)


def _remove_secret_payloads() -> None:
    """Remove uploaded credentials after any setup outcome."""
    from lib.cachyos import is_cachyos

    if is_cachyos():
        return  # The local CachyOS profile never stages controller credentials.
    if is_dry_run():
        return
    for payload_dir in (
        REMOTE_AGENT_PAYLOAD_DIR,
        REMOTE_DEVICE_PAIRING_PAYLOAD_DIR,
        REMOTE_WEB_PANEL_PAYLOAD_DIR,
        REMOTE_HEADSCALE_DNS_PAYLOAD_DIR,
        "/opt/basaltwater/" + RUNNER_PAYLOAD_NAME,
    ):
        if not os.path.isdir(payload_dir):
            continue
        try:
            if os.path.islink(payload_dir):
                os.unlink(payload_dir)
            else:
                shutil.rmtree(payload_dir)
        except OSError as exc:
            print(
                f"Warning: Failed to remove secret payload {payload_dir}: {exc}",
                file=sys.stderr,
            )


def _send_setup_notification(
    *,
    notify_specs: Optional[list[list[str]]],
    system_type: str,
    host: str,
    success: bool,
    errors: Optional[list[str]] = None,
    warnings: Optional[list[str]] = None,
    friendly_name: Optional[str] = None,
    notification_level: object = None,
    strict_https: object = None,
    ca_file: object = None,
    webhook_failures: set[WebhookFailure] | None = None,
    event_type: str = "setup",
) -> bool:
    """Send the setup result and make best-effort delivery failures visible."""
    failures = webhook_failures if webhook_failures is not None else set()
    issues: list[DeliveryIssue] = []
    unexpected_error: str | None = None
    extra_kwargs = {"warnings": warnings} if warnings else {}
    try:
        delivered = send_setup_notification(
            notify_specs=notify_specs,
            system_type=system_type,
            host=host,
            success=success,
            errors=errors,
            friendly_name=friendly_name,
            notification_level=notification_level,
            strict_https=strict_https,
            ca_file=ca_file,
            webhook_failures=failures,
            delivery_issues=issues,
            event_type=event_type,
            **extra_kwargs,
        )
    except Exception as exc:
        # Delivery must neither fail a completed setup nor mask its original
        # error. Exception text can contain a receiver URL or bearer token.
        delivered = False
        unexpected_error = type(exc).__name__
    for warning in (item for item in issues if item.warning):
        print(
            f"  ⚠ Setup notification warning ({warning.target}): "
            f"{format_delivery_issue(warning, include_target=False)}",
            file=sys.stderr,
        )
    if not delivered:
        failure_issues = [item for item in issues if not item.warning]
        if failure_issues:
            for item in failure_issues:
                trust_error = item.category in {
                    WebhookFailure.CERTIFICATE,
                    WebhookFailure.CA_FILE,
                    WebhookFailure.PANEL_CA,
                }
                prefix = "Notification error:" if trust_error else "⚠"
                print(
                    f"  {prefix} Setup notification delivery was incomplete ({item.target}): "
                    f"{format_delivery_issue(item, include_target=False)}",
                    file=sys.stderr,
                )
        elif unexpected_error is not None:
            print(
                f"  ⚠ Setup notification delivery was incomplete due to an internal error ({unexpected_error}). "
                "Update Basaltwater or run 'basaltw notify test' on this host to inspect delivery.",
                file=sys.stderr,
            )
        else:
            guidance = (
                webhook_failure_guidance(failures)
                if failures
                else "Run 'basaltw notify status' and 'basaltw notify test' on this host to inspect each target."
            )
            trust_error = failures & {WebhookFailure.CERTIFICATE, WebhookFailure.CA_FILE, WebhookFailure.PANEL_CA}
            prefix = "Notification error:" if trust_error else "⚠"
            print(f"  {prefix} Setup notification delivery was incomplete. {guidance}", file=sys.stderr)
    return delivered


def get_repository_source_path(
    git_url: str,
    deployment_mode: str,
    dry_run: bool = False
) -> tuple[str, str]:
    """
    Get the uploaded source path for a repository.

    Repositories are cloned by the local launcher and uploaded with basaltwater,
    so private repositories only require local access. The remote never fetches
    from Git directly; deployment modes control rebuild behavior, not source
    acquisition.

    Returns: (source_path, commit_hash). Missing uploads are fatal because
    continuing would make Nginx reconciliation remove otherwise-live routes.
    """
    repo_name = extract_repo_name(git_url)
    cache_path = os.path.join('/opt/basaltwater/deployments', repository_stage_name(git_url))

    if not os.path.exists(cache_path):
        raise RuntimeError(
            f"Uploaded repository files not found at {cache_path} for {git_url}"
        )

    commit_hash = ""
    commit_file = f'{cache_path}.commit'
    if os.path.exists(commit_file):
        try:
            with open(commit_file, 'r') as f:
                content = f.read().strip()
                if content:
                    commit_hash = content
        except OSError:
            pass

    mode_label = deployment_mode if deployment_mode in {"default", "lite", "full"} else "default"
    print(f"\nUsing uploaded {repo_name} ({mode_label} mode)")
    return (cache_path, commit_hash)


def enable_detected_build_runtimes(config: SetupConfig) -> None:
    """Enable target runtimes required by uploaded deployment sources.

    The controller already uploads repositories before remote setup starts, so
    the target can select a build runtime without project-specific CLI flags.
    Explicit runtime choices remain supported; detection only adds missing
    requirements. Artifact-mode replay uses only retained target inputs and
    must not inspect uploaded source or infer build tools.
    """
    if config.artifact_deployments or not config.deploy_specs:
        return

    required_versions: list[tuple[int, int, int]] = []
    for _deploy_spec, git_url in config.deploy_specs:
        repo_name = extract_repo_name(git_url)
        repo_path = os.path.join("/opt/basaltwater/deployments", repository_stage_name(git_url))
        project_files = _find_project_runtime_files(repo_path)
        manifest = load_manifest(repo_path)
        required = (
            set(manifest.build_runtimes)
            if manifest is not None and manifest.build_runtimes is not None
            else {runtime for runtime, files in project_files.items() if files}
        )
        if "node" in required and not config.install_node:
            config.install_node = True
            print(f"Build requires Node.js in {repo_name}; enabling target Node.js runtime")
        if "python" in required and not config.install_python:
            config.install_python = True
            print(f"Build requires Python in {repo_name}; enabling target Python runtime")
        if "go" in required:
            if not config.install_go:
                config.install_go = True
                print(f"Build requires Go in {repo_name}; enabling target Go runtime")
            for go_mod in project_files["go"]:
                try:
                    with open(go_mod, "r", encoding="utf-8") as handle:
                        match = re.search(
                            r"^go\s+(\d+)\.(\d+)(?:\.(\d+))?\s*$",
                            handle.read(),
                            re.MULTILINE,
                        )
                except OSError:
                    match = None
                if match:
                    required_versions.append(tuple(int(part or 0) for part in match.groups()))

    if required_versions:
        version = max(required_versions)
        os.environ["BASALTWATER_GO_VERSION"] = ".".join(str(part) for part in version)


def _find_project_runtime_files(repo_path: str) -> dict[str, list[str]]:
    """Find runtime marker files in a repository, including monorepo children."""
    markers = {
        "go": {"go.mod"},
        "node": {"package.json"},
        "python": {"pyproject.toml", "uv.lock", "requirements.txt"},
    }
    found: dict[str, list[str]] = {runtime: [] for runtime in markers}
    if not os.path.isdir(repo_path):
        for runtime, filenames in markers.items():
            found[runtime] = [
                os.path.join(repo_path, filename)
                for filename in filenames
                if os.path.isfile(os.path.join(repo_path, filename))
            ]
        return found

    ignored = {".git", ".basaltwater", ".venv", "node_modules", "vendor"}
    for current_dir, directories, filenames in os.walk(repo_path):
        directories[:] = [name for name in directories if name not in ignored]
        names = set(filenames)
        for runtime, runtime_markers in markers.items():
            found[runtime].extend(
                os.path.join(current_dir, filename)
                for filename in sorted(names & runtime_markers)
            )
    return found


def _load_args_file(args_file: str) -> list[str]:
    try:
        with open(args_file, "r", encoding="utf-8") as file_obj:
            payload = json.load(file_obj)
    finally:
        try:
            os.unlink(args_file)
        except FileNotFoundError:
            pass
        except OSError as exc:
            print(f"Warning: Failed to remove args file {args_file}: {exc}", file=sys.stderr)

    if not isinstance(payload, list):
        raise ValueError("Args file must contain a JSON list")
    if not all(isinstance(arg, str) for arg in payload):
        raise ValueError("Args file entries must all be strings")
    return list(payload)


def _resolve_cli_args(argv: list[str], resources: ExitStack | None = None) -> list[str]:
    args_file_parser = argparse.ArgumentParser(add_help=False)
    args_file_parser.add_argument("--args-file")
    parsed, remaining = args_file_parser.parse_known_args(argv)
    if not parsed.args_file:
        return argv
    tokens = _load_args_file(parsed.args_file) + remaining
    if resources is not None:
        from lib.setup_releases import load_release_pages
        from lib.release_management import setup_release_pages

        resources.enter_context(setup_release_pages(load_release_pages(parsed.args_file)))
    return tokens


def _print_setup_banner(message: str) -> None:
    print("=" * 60)
    print(message)
    print("=" * 60, flush=True)


def _print_dry_run_plan(steps: list[tuple[str, StepFunc]]) -> None:
    """Print the setup plan without invoking mutating step functions."""
    print("\nSetup plan:")
    for index, (name, _function) in enumerate(steps, 1):
        print(f"  {index:02d}. {name}")
    print("\n[DRY-RUN] No setup steps were executed and no target files were changed.")


@contextmanager
def _show_setup_step(
    name: str,
    position: tuple[int, int] | None = None,
    *,
    config: SetupConfig | None = None,
) -> Iterator[None]:
    report = get_setup_report()
    if report is not None:
        report.set_step(name)
    prefix = ""
    if position is not None:
        index, total = position
        prefix = f"{progress_bar(index, total)} [{index}/{total}] "
    print(f"\n{prefix}{name}", flush=True)
    started = time.monotonic()
    deferred_before = len(deferred_updates(config))
    try:
        yield
    except Exception as exc:
        elapsed = time.monotonic() - started
        # Keep the report to one line while preserving the original exception.
        summary = " ".join(str(exc).split())
        print(f"  ✗ Step '{name}' failed: {summary} ({elapsed:.1f}s)", flush=True)
        raise
    else:
        elapsed = time.monotonic() - started
        if len(deferred_updates(config)) > deferred_before:
            print(
                f"  ! Step finished with deferred update(s) in {elapsed:.1f}s; continuing setup",
                flush=True,
            )
        else:
            print(f"  ✓ Step completed in {elapsed:.1f}s", flush=True)
    finally:
        if report is not None:
            report.set_step(None)


def _print_setup_complete(total_steps: int, message: str) -> None:
    print(f"\n{progress_bar(total_steps, total_steps)} Complete!\n")
    _print_setup_banner(f"✓ {message}")


def _save_setup_state(config: SetupConfig) -> None:
    """Record the applied setup before dispatching deferred work."""
    context = dict(_active_setup_operation[1].context) if _active_setup_operation else {}
    _transition_setup_operation("finalizing", context)
    save_machine_state(
        machine_type=config.machine_type,
        system_type=config.system_type,
        username=config.username,
    )
    config_dict = config.to_dict()
    config_dict["system_type"] = config.system_type
    save_setup_config(config_dict)
    _complete_setup_operation()


def setup_finalization_steps(config: SetupConfig) -> list[tuple[str, StepFunc]]:
    """Use the same final steps in the refresh preview and the target runner."""
    steps = [("Saving machine state and setup configuration", _save_setup_state)]
    if "t3code" in (config.web_interfaces or []) and can_manage_system_services(config.machine_type):
        from common.t3code_completion import queue_completion

        steps.append(("Queuing T3 Code reload", queue_completion))
    return steps


def config_from_remote_args(
    args: argparse.Namespace, *, preserve_samba_accounts: bool = False,
) -> SetupConfig:
    if args.custom_steps:
        system_type = "custom_steps"
    elif args.system_type:
        system_type = args.system_type
    else:
        raise ValueError("Either --system-type or --steps must be specified")
    
    args.host = "localhost"
    
    config = SetupConfig.from_args(args, system_type)
    config.machine_type = resolve_machine_type(config.machine_type)
    if config.custom_steps and config.no_sudo is not None:
        raise ValueError("--sudo and --no-sudo require a full VM setup")
    if config.no_sudo is not None or config.privilege_broker_port is not None:
        # Recheck "auto" after target detection, before changing user groups.
        from lib.privilege_setup import validate_broker_settings

        validate_broker_settings(config)
    validate_kiosk_settings(config)
    validate_blender_profile(config)
    validate_agent_repositories(config.agent_repos)
    validate_agent_git_settings(config)
    validate_browser_automation_settings(config)
    validate_configured_storage_specs(config)
    validate_web_interface_settings(config)
    if preserve_samba_accounts:
        validate_samba_share_specs(config.samba_shares, config.share_credentials, require_passwords=False)
        if config.samba_shares:
            from smb.samba_steps import preflight_samba_shares

            preflight_samba_shares(config, preserve_accounts=True)
    else:
        validate_samba_share_specs(config.samba_shares, config.share_credentials)
        validate_samba_share_credentials(config)
    validate_smb_mount_specs(config.smb_mounts)
    validate_gogs_settings(config)
    validate_homebox_settings(config)
    validate_swap_settings(config)
    validate_vm_storage_settings(config, require_provisioning=False)
    validate_network_setup_settings(config)
    validate_rdp_settings(config)
    
    return config


def _run_main() -> int:
    with ExitStack() as resources:
        return _run_setup_args(_resolve_cli_args(sys.argv[1:], resources))


def _run_setup_args(argv: list[str]) -> int:
    parser = create_setup_argument_parser(
        description="Remote system setup",
        for_remote=True,
        allow_steps=True
    )
    parser.add_argument("--artifact-releases-json", help=argparse.SUPPRESS)
    parser.add_argument("--expected-setup-revision", help=argparse.SUPPRESS)
    parser.add_argument("--account-policy-request", help=argparse.SUPPRESS)
    parser.add_argument("--prepare-tailscale-client", action="store_true", help=argparse.SUPPRESS)
    
    args = parser.parse_args(argv)
    expected_json = getattr(args, "artifact_releases_json", None)
    if expected_json is not None and (
        not args.artifact_deployments or args.system_type not in {"server_lite", "server_web"}
        or args.custom_steps
    ):
        raise ValueError("Expected releases require an artifact server profile")

    set_dry_run(bool(args.dry_run))

    if args.system_type == "agent_cachyos":
        from lib.cachyos import cachyos_config_from_args

        # This process is already on the target. The workstation mutation API
        # accepts only local targets, independently of the controller address.
        args.host = "localhost"
        return run_cachyos_setup(cachyos_config_from_args(args, for_remote=True))
    from lib.cachyos import is_cachyos

    if is_cachyos():
        raise ValueError("CachyOS supports only the local agent_cachyos setup profile")

    if args.deploy_latest:
        os.environ["BASALTWATER_DEPENDENCY_MIN_AGE_DAYS"] = "0"

    if args.dry_run:
        _print_setup_banner("DRY-RUN MODE ENABLED")
    
    try:
        config = config_from_remote_args(
            args, preserve_samba_accounts=getattr(args, "expected_setup_revision", None) is not None,
        )
        if (expected_revision := getattr(args, "expected_setup_revision", None)) is not None and (
            config.custom_steps or not re.fullmatch(r"[a-f0-9]{64}", expected_revision)
        ):
            raise ValueError("Expected saved setup revision requires a full setup and a valid revision")
    except ValueError as e:
        print(f"Error: {e}")
        return 1
    
    # When using --deploy-latest with lite mode, upgrade to default mode for fresh clone
    if args.deploy_latest and config.deployment_mode == "lite":
        config.deployment_mode = "default"

    if not validate_username(config.username):
        print(f"Error: Invalid username: {config.username}")
        return 1

    if getattr(args, "prepare_tailscale_client", False):
        from lib.builds.coordinator import LOCK, maintenance
        from plugins.headscale import prepare_tailscale_client

        if expected_json is not None or config.custom_steps:
            raise ValueError("Client preparation cannot apply an artifact profile or custom steps")
        with (maintenance() if not args.dry_run and os.path.lexists(LOCK) else nullcontext()), \
                machine_type_context(config.machine_type):
            prepare_tailscale_client(config)
        return 0

    if config.custom_steps == "bootstrap_build_target":
        from common.build_target_bootstrap import bootstrap_build_target
        from lib.builds.coordinator import LOCK, maintenance

        if expected_json is not None:
            raise ValueError("Target bootstrap cannot replay expected artifact releases")
        with (maintenance() if not args.dry_run and os.path.lexists(LOCK) else nullcontext()), \
                machine_type_context(config.machine_type):
            bootstrap_build_target(config)
        return 0

    if expected_json is not None:
        from common.build_target_refresh import expected_artifact_setup
        from lib.atomic_io import parse_json

        if config.build_target_enrollment is not None or config.disable_build_target:
            raise ValueError("Expected artifact setup cannot change target enrollment")
        if len(expected_json.encode("utf-8")) > 16 * 1024:
            raise ValueError("Expected artifact release input exceeds its bound")
        with expected_artifact_setup(config, parse_json(expected_json)):
            result = _run_configured_setup(config, args)
            if result != 0:
                raise RuntimeError("Final artifact profile did not complete successfully")
            return result
    return _run_configured_setup(config, args)


@guarded_setup
def _run_configured_setup(config: SetupConfig, args: argparse.Namespace) -> int:
    """Exclude all build producers before any setup package or service change."""
    from lib.builds.coordinator import LOCK, ensure_coordinator, maintenance

    selected = (config.is_build_server or config.enable_github_runner
                or config.system_type == "server_github_runner")
    if not args.dry_run and (selected or os.path.lexists(LOCK)):
        from common.service_tools.build_host import require_platform
        from web.webhook_build_steps import reject_legacy_build_services
        from web.github_runner_steps import reject_active_legacy_runner

        require_platform()
        reject_legacy_build_services()
        reject_active_legacy_runner()
        ensure_coordinator()
        with maintenance():
            return _run_configured_setup_locked(config, args)
    return _run_configured_setup_locked(config, args)


def _resolve_sudo_policy(config: SetupConfig, args: argparse.Namespace) -> None:
    """Check target restrictions before setup_user, even on a new controller."""
    from common.privilege_broker_steps import restricted_polkit_user
    from lib.machine_state import _validate_setup_config
    from lib.privilege_setup import no_sudo_receipt, preserve_no_sudo, saved_no_sudo
    from lib.state_read import read_state_object

    # The managed rule can already be active if setup stopped before saving.
    restricted = restricted_polkit_user()
    if config.no_sudo is None:
        previous = read_state_object(SETUP_CONFIG_FILE)
        if previous is not None and _validate_setup_config(previous):
            raise ValueError("Invalid saved setup. Restore the target account policy before running setup.")
        if restricted == config.username or (
            previous and previous["username"] == config.username and saved_no_sudo(previous)
        ):
            preserve_no_sudo(config)
            if request_id := getattr(args, "account_policy_request", None):
                print(no_sudo_receipt(request_id), flush=True)
            print("Preserving the saved --no-sudo policy. Use --sudo to restore password-required sudo.")
    if config.no_sudo is not None and restricted not in (None, config.username):
        raise ValueError("The managed polkit rule belongs to another account")


def _run_configured_setup_locked(config: SetupConfig, args: argparse.Namespace) -> int:
    """Apply the ordinary plan, optionally inside caller-held artifact exclusion."""
    enable_detected_build_runtimes(config)

    if config.custom_steps == "reconcile_samba_shares":
        from smb.share_management import apply_share_update

        detect_os()
        print("Configuring Samba shares only...")
        if args.dry_run:
            print("[DRY-RUN] Would reconcile Samba shares")
            return 0
        apply_share_update(config)
        print("✓ Samba share update complete")
        return 0
    
    if config.username != "root" and not args.dry_run:
        _resolve_sudo_policy(config, args)

    print_setup_summary(config, f"Remote Setup ({config.system_type})")
    sys.stdout.flush()

    detected_os = detect_os()
    print(f"OS: {detected_os}")
    sys.stdout.flush()

    if config.antistatic_server or config.antistatic_db:
        from game.antistatic_steps import preflight_antistatic_releases

        print("Preflighting Antistatic releases...")
        preflight_antistatic_releases(config)
        sys.stdout.flush()
    
    print(f"Machine type: {config.machine_type}")
    sys.stdout.flush()
    
    with machine_type_context(config.machine_type):
        steps = get_steps_for_system_type(config)
    if not args.dry_run and not config.custom_steps:
        # Check the selected logins before changing the account or replacing
        # an existing listener. Each installer checks its own login again.
        from lib.privilege_setup import AGENT_VM_PROFILES

        try:
            if config.username != "root" and config.system_type in AGENT_VM_PROFILES | {"server_github_runner"}:
                from common.privilege_broker_steps import preflight_vm_operator

                preflight_vm_operator(config.username)
            if config.web_panel_port is not None:
                from common.web_panel_steps import preflight_web_panel_auth

                preflight_web_panel_auth(config.username)
            if config.privilege_broker_port is not None:
                from common.privilege_broker_steps import preflight_approval_panel_auth

                preflight_approval_panel_auth(config)
        except (OSError, RuntimeError, ValueError) as exc:
            print(f"Error: {exc}")
            return 1
    if config.device_pairing_providers:
        from common.t3code_steps import (
            DEVICE_PAIRING_AUTH_FILE,
            DEVICE_PAIRING_PAYLOAD_FILE,
            _validate_htpasswd_file,
            install_t3code_web,
        )

        if any(step is install_t3code_web for _, step in steps):
            auth_file = (DEVICE_PAIRING_PAYLOAD_FILE if os.path.lexists(DEVICE_PAIRING_PAYLOAD_FILE)
                         else DEVICE_PAIRING_AUTH_FILE)
            if not os.path.lexists(auth_file):
                print("Error: Device pairing needs --device-pairing-auth-file on first setup "
                      "or credentials entered through --interactive")
                return 1
            try:
                _validate_htpasswd_file(auth_file)
            except (OSError, RuntimeError) as exc:
                print(f"Error: {exc}")
                return 1
    from plugins.post_setup import build_post_setup_steps

    steps.extend(build_post_setup_steps(
        config, get_repository_source_path,
        preserve_samba_accounts=getattr(args, "expected_setup_revision", None) is not None,
    ))
    steps.extend(setup_finalization_steps(config))

    if args.dry_run:
        _print_dry_run_plan(steps)
        print()
        _print_setup_banner("✓ Remote setup dry-run complete!")
        return 0

    if expected_revision := getattr(args, "expected_setup_revision", None):
        _begin_setup_operation(config, expected_revision=expected_revision)
    else:
        _begin_setup_operation(config)

    if config.include_desktop:
        from desktop.session_steps import assert_desktop_idle

        # Check before common package upgrades can disturb a graphical session.
        assert_desktop_idle(config)
    
    report = get_setup_report()
    
    total_steps = len(steps)
    timer_batch = batch_maintenance_timers() if not config.custom_steps else nullcontext()
    with timer_batch:
        for i, (name, func) in enumerate(steps, 1):
            step_key = (getattr(func, "__module__", ""), getattr(func, "__name__", ""))
            _transition_setup_operation(
                "applying",
                {
                    "machine_type": config.machine_type,
                    "system_type": config.system_type,
                    "username": config.username,
                    "step": name,
                    "step_index": i,
                    "step_count": total_steps,
                },
            )
            try:
                if not config.custom_steps and step_key in _MAINTENANCE_TIMER_FLUSH_BEFORE_STEPS:
                    flush_maintenance_timers()
                with _show_setup_step(name, (i, total_steps), config=config), machine_type_context(config.machine_type):
                    func(config)
                    if (
                        not config.custom_steps
                        and step_key == ("common.common_steps", "update_and_upgrade_packages")
                    ):
                        from lib.setup_packages import preinstall_planned_packages

                        preinstall_planned_packages(config, steps[i:])
            except Exception as e:
                if config.notify_specs:
                    # Step labels and exception messages can include operator input.
                    _send_setup_notification(
                        notify_specs=config.notify_specs,
                        system_type=config.system_type,
                        host=config.host,
                        success=False,
                        errors=[f"Step {i} of {total_steps} failed ({type(e).__name__}). Inspect local setup output."],
                        friendly_name=config.friendly_name,
                        notification_level=config.notification_level,
                        strict_https=config.notification_strict_https,
                        ca_file=config.notification_ca_file,
                    )
                raise

    deferred = deferred_updates(config)
    _print_setup_complete(
        total_steps,
        "Remote setup complete with deferred upstream updates!"
        if deferred
        else "Remote setup complete!",
    )
    if report is not None:
        report.include_disk_usage(config.username)
    
    if config.notify_specs:
        warnings = [item.failure.notification_summary() for item in deferred] or None
        _send_setup_notification(
            notify_specs=config.notify_specs,
            system_type=config.system_type,
            host=config.host,
            success=True,
            warnings=warnings,
            friendly_name=config.friendly_name,
            notification_level=config.notification_level,
            strict_https=config.notification_strict_https,
            ca_file=config.notification_ca_file,
        )

    return 0


def _send_cachyos_setup_notification(
    config: SetupConfig,
    *,
    success: bool,
    errors: list[str] | None = None,
    warnings: list[str] | None = None,
    event_type: str = "setup",
) -> None:
    """Deliver and record the local result without changing the setup outcome."""
    try:
        host = socket.gethostname()
    except OSError:
        host = config.host
    webhook_failures: set[WebhookFailure] = set()
    delivered = _send_setup_notification(
        notify_specs=config.notify_specs, system_type=config.system_type,
        host=host, success=success, errors=errors, warnings=warnings,
        notification_level=config.notification_level,
        strict_https=config.notification_strict_https,
        ca_file=config.notification_ca_file,
        webhook_failures=webhook_failures,
        event_type=event_type,
    )
    try:
        from lib.cachyos_notification_state import record_notification_result

        record_notification_result(
            config,
            success=success,
            delivered=delivered,
            failures=webhook_failures,
            event_type=event_type,
            has_warnings=bool(warnings),
        )
    except Exception:
        print("  ⚠ Could not record webhook delivery metadata; setup outcome retained.", file=sys.stderr)


def run_cachyos_setup(config: SetupConfig) -> int:
    """Apply only the local workstation plugin, as the existing desktop user."""
    from lib.cachyos import validate_cachyos_config
    from common.cachyos_t3 import setup_completion_lock

    previous_dry_run = is_dry_run()
    local_report = SetupReport() if not config.dry_run and get_setup_report() is None else None
    set_dry_run(config.dry_run)
    try:
        with ExitStack() as stack:
            validate_cachyos_config(config)
            stack.enter_context(setup_completion_lock(config))
            if local_report is not None:
                # Keep T3 completion excluded until the terminal report is printed.
                stack.callback(local_report.render)
                stack.enter_context(local_report.activate())
                stack.enter_context(local_report.capture())
            return _run_cachyos_setup_locked(config)
    finally:
        set_dry_run(previous_dry_run)


def _run_cachyos_setup_locked(config: SetupConfig) -> int:
    """Retain completion exclusion through the final notifications and queue."""
    from lib.cachyos import preflight_cachyos

    if config.dry_run:
        _print_setup_banner("DRY-RUN MODE ENABLED")
        print()
    _print_setup_banner(f"CachyOS Workstation Setup ({config.system_type})")
    print(f"User: {config.username}")
    print(f"Agent tools: {', '.join(config.selected_agent_tools())}", flush=True)
    targets = parse_notification_args(
        config.notify_specs, config.notification_level, config.notification_strict_https, config.notification_ca_file,
    )
    if any(target.auto_enroll and target.level != "off" for target in targets):
        print("Web panel notifications can enroll a private CA on first use. "
              "Use --notification-strict-https outside a trusted LAN.")

    if config.dry_run:
        preflight_cachyos(config)
        steps = get_steps_for_system_type(config)
        print("Hardware checks: run during setup")
        _print_dry_run_plan(steps)
        if config.notify_specs:
            print("[DRY-RUN] Would send the setup result to configured webhooks, subject to notification level")
        print()
        _print_setup_banner("✓ CachyOS setup dry-run complete!")
        return 0

    current_step = "Checking workstation prerequisites"
    from common.cachyos_steps import upgrade_cachyos_packages
    current_function = None
    try:
        with _show_setup_step(current_step):
            preflight_cachyos(config)
            steps = get_steps_for_system_type(config)
        for index, (name, function) in enumerate(steps, 1):
            current_step = name
            current_function = function
            with _show_setup_step(name, (index, len(steps)), config=config):
                function(config)
    except Exception as exc:
        if config.notify_specs:
            _send_cachyos_setup_notification(
                config, success=False,
                event_type="maintenance.cachyos.update" if current_function is upgrade_cachyos_packages else "setup",
                # Do not forward arbitrary command output or personal
                # paths/credentials in a setup exception to the receiver.
                errors=[f"{current_step} failed ({type(exc).__name__}); inspect local setup output."],
            )
        raise
    deferred = deferred_updates(config)
    if config.notify_specs:
        warnings = [item.failure.notification_summary() for item in deferred] or None
        _send_cachyos_setup_notification(config, success=True, warnings=warnings)
    from common.cachyos_reboot import report_reboot_notice
    from common.cachyos_t3 import finalize_setup

    with _show_setup_step("Finalizing workstation setup", config=config):
        report_reboot_notice(config)
        finalize_setup(config)
    _print_setup_complete(
        len(steps),
        "CachyOS coding setup complete with deferred upstream updates!"
        if deferred
        else "CachyOS coding setup complete!",
    )
    print("  Authenticate providers locally before starting work.")
    if report := get_setup_report():
        report.include_disk_usage(config.username)
    return 0


def main() -> int:
    global _active_setup_operation, _completed_setup_store
    report = SetupReport()
    try:
        with report.activate(), report.capture():
            try:
                result = _run_main()
            except Exception as exc:
                try:
                    _record_setup_failure(exc)
                except Exception:
                    # The original marker still guards the partial setup. A
                    # storage failure while annotating it must not hide the
                    # exception that interrupted the actual operation.
                    print(
                        "Warning: Could not record setup failure details; preserve "
                        "the setup marker and inspect the original error.", file=sys.stderr,
                    )
                raise
            finally:
                _remove_secret_payloads()
    finally:
        try:
            report.render()
        finally:
            if _active_setup_operation is not None:
                _active_setup_operation[0].close()
                _active_setup_operation = None
            if _completed_setup_store is not None:
                _completed_setup_store.close()
                _completed_setup_store = None
    return result


if __name__ == "__main__":
    def terminate_setup(_signum, _frame):
        raise KeyboardInterrupt("Setup terminated")
    signal.signal(signal.SIGTERM, terminate_setup)
    sys.exit(main())

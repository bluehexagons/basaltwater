"""Controller orchestration of explicitly selected remote setup builds."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, suppress
import copy
from dataclasses import asdict
import hashlib
import ipaddress
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from threading import Event, Lock, Thread
import time
from typing import Any
import uuid

from lib.atomic_io import write_json_atomic
from lib.builds.client import BuildHostClient, BuildHostConnectionError, _open_private_directory
from lib.builds.delivery import (
    BuildDeliveryController, DeliveryRecoveryRequired, DeliveryStepError, MAX_CONTEXT_BYTES, MAX_PLANS, PROGRESS_INTERVAL,
    DeliveryPlan, DeliveryReceipt, StagingRecoveryConflict, TAGS_CHANGED, _check_workspace_capacity,
)
from lib.builds.protocol import encode_document
from lib.builds.reuse import BuildCache, FinishedBuild, site_name
from lib.builds.selection import SSHEndpoint, resolve_saved_builder, resolve_target_endpoint
from lib.builds.setup_plan import prepare_delivery_plan
from lib.builds.setup_routes import preflight_conversion_routes
from lib.builds.setup_history import count_retained_attempts, record_setup_success
from lib.builds.setup_recovery import (
    REPLACEABLE_BUILD_FAILURES, load_bootstrap_attempt, load_delivery_attempt, load_retryable_delivery,
)
from lib.builds.setup_retention import prune_build_cache, retire_attempts
from lib.builds.setup_state import BuildSetupRecoveryRequired, build_setup_journal_path, require_no_pending_build_setup
from lib.builds.storage_preflight import (
    _TARGET_RUNTIME, observe_builder_queue, preflight_delivery_storage, recover_stage_storage,
    require_unadmitted_request,
)
from lib.builds.target_client import BuildTargetClient, TargetConnectionError
from lib.builds.target_policy import authorize_target_deployment
from lib.builds.target_routing import routing_for_config
from lib.builds.target_service import RELEASE_REJECTED
from lib.config import SetupConfig
from lib.operation_state import OperationRecord, OperationStateStore
from lib.ssh_control_session import SSHControlError
from lib.ssh_utils import build_ssh_command, reuse_strict_root_connection, strict_ssh_transport
from lib.setup_rules.deployments import validate_deploy_specs
from lib.validation import validate_network_ip, validate_network_ip_or_cidr
from lib.workspace import get_workspace_dir


MAX_RETAINED_ATTEMPTS = 32
MAX_PREPARED_BYTES = 32 * 1024**2

# Run against the target's installed ledger. Setup has already updated it to
# this version, except when a delivery is retried from a newer controller.
# Only root setup access can extend a still-desired lease.
RENEW_STAGE_RESERVATIONS = _TARGET_RUNTIME + r'''

def renew():
    if os.geteuid() != 0 or "SSH_ORIGINAL_COMMAND" in os.environ:
        raise PermissionError
    load_target_runtime()
    from common.service_tools.build_target import load_config
    from lib.builds.admission import DeploymentAdmissionStore
    from lib.builds.target_maintenance import target_maintenance
    from lib.maintenance_lock import maintenance_lock

    owner, entries = sys.argv[1], json.loads(sys.argv[2])
    keys = {"operation_id", "generation", "application", "project", "request_id",
            "request_sha256", "source", "bindings_sha256", "idempotency_key"}
    if (not isinstance(entries, list) or not 1 <= len(entries) <= 16
            or any(not isinstance(entry, dict) or set(entry) != keys | {"ttl_seconds"}
                   or type(entry["ttl_seconds"]) is not int or entry["ttl_seconds"] < 1
                   or type(entry["generation"]) is not int for entry in entries)
            or len({entry["operation_id"] for entry in entries}) != len(entries)
            or len({entry["application"] for entry in entries}) != len(entries)):
        raise ValueError
    with maintenance_lock(build_slot=False) as acquired:
        if not acquired or os.path.lexists("/var/lib/basaltwater/setup-operation.json"):
            raise RuntimeError
        with target_maintenance():
            roots = load_config()["roots"]
            if os.path.lexists(os.path.join(roots["releases"], "activation.json")):
                raise RuntimeError
            admissions = DeploymentAdmissionStore(os.path.join(roots["admission"], "admissions.json"))
            with admissions._locked(initialize=False) as state:
                now = admissions._now()
                changed = False
                for entry in entries:
                    record = admissions._owned_record(state, entry["operation_id"], owner)
                    if (record["state"] != "reserved"
                            or state["desired_generations"][record["application"]] != record["generation"]
                            or any(record[key] != entry[key] for key in keys)):
                        raise ValueError
                    if record["expires_at"] <= now:
                        record["expires_at"] = now + min(3600, entry["ttl_seconds"])
                        changed = True
                if changed:
                    admissions._save(state)


try:
    renew()
except ImportError:
    sys.exit(os.EX_UNAVAILABLE)
except (OSError, ValueError, RuntimeError, KeyError, TypeError):
    sys.exit(os.EX_TEMPFAIL)
'''


def _renew_staging_reservations(endpoint: SSHEndpoint, entries: list[dict[str, Any]]) -> None:
    payload = encode_document(entries, maximum=MAX_CONTEXT_BYTES).decode()
    arguments = ["/usr/bin/python3", "-IB", "-c", RENEW_STAGE_RESERVATIONS, endpoint.principal, payload]
    with strict_ssh_transport(endpoint.host, identity_file=endpoint.identity_file,
                              known_hosts_path=endpoint.known_hosts_file, port=endpoint.port):
        command = build_ssh_command(endpoint.host, "root", remote_command=shlex.join(arguments))
        try:
            subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=60, check=True)
        except (OSError, subprocess.SubprocessError) as error:
            message = "Could not confirm renewal of the original target reservations."
            if isinstance(error, subprocess.CalledProcessError) and error.returncode == os.EX_UNAVAILABLE:
                message += " The target runs a different Basaltwater version. Retry with the version that started this setup."
            raise ValueError(message) from None


def _prepare_sources(specs: list[list[str]], destination: str) -> list[Any]:
    from lib.builds.setup_sources import prepare_setup_sources

    return prepare_setup_sources(specs, destination)


def _private_directory(path: str) -> None:
    """Create one controller-owned directory and validate its entire ancestry."""
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    descriptor = _open_private_directory(path)
    try:
        # Also repair a prior failed publication sync before reusing a path.
        os.fsync(descriptor)
        parent = os.open(os.path.dirname(path), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    finally:
        os.close(descriptor)


def validate_build_setup_selection(config: SetupConfig, *, require_enrollment: bool = True) -> None:
    """Check selected-build configuration before provisioning or saving state.

    This is a local, side-effect-free check. Builder selection, source planning
    and live target probes still run under the setup-target lock at execution.
    CLI enrollment generation may defer the enrollment requirement until its
    validated snapshot is ready.
    """
    from common.build_target_refresh import validate_artifact_refresh

    validate_artifact_refresh(config)
    validate_deploy_specs(config.deploy_specs)
    if (not config.build_on or not config.deploy_specs or config.disable_build_target
            or (require_enrollment and config.build_target_enrollment is None)):
        raise ValueError("Build-on setup requires deployments and target enrollment")
    if config.machine_type not in {"vm", "hardware"} or config.host in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("Build-on setup requires a remote Debian VM or physical target")
    if config.system_type not in {"server_lite", "server_web"}:
        raise ValueError("First-slice build-on targets require server_lite or server_web")
    if config.activate_network:
        raise ValueError("First-slice build-on target setup cannot activate network address changes")
    if (config.custom_steps or config.is_build_server or config.install_go or config.install_node
            or config.install_node_versions or config.install_godot):
        raise ValueError("Build-on target setup cannot request builder roles, custom steps or build toolchains")


def _preflight_target(config: SetupConfig, endpoint: SSHEndpoint, *, resume_bootstrap: bool = False,
                      retry_delivery: bool = False) -> None:
    """Read platform and migration prerequisites without bootstrapping code."""
    # The target may predate managed builders. Only return a status for the
    # existing tunnel state, never its routes or credentials metadata.
    script = """
import hashlib, ipaddress, json, os, platform, stat, sys

def managed_marker(path, field, missing):
    # Match the conversion snapshot reader's on-disk limit. Never follow a
    # substituted symlink or block opening a special file in a preflight.
    limit = 4096 if field == 'sha256' else 8 * 1024 * 1024
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
                    or info.st_nlink != 1 or info.st_uid != os.geteuid()):
                return 'invalid'
            raw = stream.read(limit + 1)
        if field == 'sha256':
            return hashlib.sha256(raw).hexdigest() if len(raw) <= limit else 'invalid'
        value = json.loads(raw) if len(raw) <= limit else None
    except FileNotFoundError:
        return missing
    except (OSError, ValueError, RecursionError):
        return 'invalid'
    if field == 'enrollment_ready':
        return (isinstance(value, dict) and value.get('state') == 'enabled'
                and 'pending' in value and value['pending'] is None)
    value = value.get(field) if isinstance(value, dict) else None
    if field == 'schema':
        return 2 if type(value) is int and value == 2 else 'invalid'
    return value if value in ('captured', 'completed') else 'invalid'

def tunnel_selection():
    if sys.argv[1] != 'cloudflare':
        return None
    limit = 1024 * 1024
    try:
        descriptor = os.open('/etc/cloudflared/tunnel-state.json',
                             os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, 'rb') as stream:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                return 'invalid'
            raw = stream.read(limit + 1)
        state = json.loads(raw) if len(raw) <= limit else None
    except FileNotFoundError:
        return 'new'
    except (OSError, ValueError, RecursionError):
        return 'invalid'
    if not isinstance(state, dict):
        return 'invalid'
    # The final tunnel update loads these fields before it can reconcile routes.
    if any(not isinstance(state.get(key, False), bool) for key in ('pending_activation', 'allow_direct')):
        return 'invalid'
    sources = state.get('access_sources', [])
    if not isinstance(sources, list) or any(not isinstance(source, str) for source in sources):
        return 'invalid'
    try:
        for source in sources:
            ipaddress.ip_network(source, strict=False)
    except ValueError:
        return 'invalid'
    sites = state.get('sites')
    if not isinstance(sites, list) or any(
        not isinstance(site, dict) or not isinstance(site.get('hostname'), str)
        or not site['hostname'] or site.get('service') != 'http://localhost:80'
        for site in sites
    ):
        return 'invalid'
    tunnel = state.get('tunnel')
    if (not isinstance(tunnel, dict)
            or any(not isinstance(tunnel.get(key), str) or not tunnel[key]
                   for key in ('name', 'id', 'credentials_file'))
            or not os.path.isabs(tunnel['credentials_file'])):
        return 'invalid'
    keys = {'hostnames', 'managed_hostnames'}
    if keys.isdisjoint(state):
        return 'legacy'
    if any(not isinstance(state.get(key), list)
           or any(not isinstance(name, str) or not name for name in state[key]) for key in keys):
        return 'invalid'
    if not os.path.isfile(tunnel['credentials_file']):
        return 'credentials_unavailable'
    return 'selected'

os_release = platform.freedesktop_os_release()
enrollment = '/etc/basaltwater/build-target'
conversion = '/var/lib/basaltwater/build-conversion.json'
release_root = '/var/lib/basaltwater/build-target/releases'
conversion_state = managed_marker(conversion, 'state', 'absent')
print(json.dumps({
    'uid': os.geteuid(), 'os': os_release.get('ID'), 'version': os_release.get('VERSION_ID'),
    'architecture': platform.machine(), 'ssh_peer': os.environ.get('SSH_CONNECTION', '').split()[:1],
    'conversion_pending': conversion_state not in ('absent', 'completed'),
    'conversion_captured': conversion_state == 'captured',
    'conversion_snapshot_absent': conversion_state == 'absent',
    'setup_pending': os.path.lexists('/var/lib/basaltwater/setup-operation.json'),
    'activation_pending': os.path.lexists(release_root + '/activation.json'),
    'routing_sha256': managed_marker(release_root + '/routing.json', 'sha256', None),
    'legacy_ssh': os.path.lexists('/var/lib/basaltwater/build-target-ssh'),
    'enrollment_schema': managed_marker(enrollment + '/.managed.json', 'schema', None),
    'enrollment_ready': managed_marker(enrollment + '/.managed.json', 'enrollment_ready', False),
    'enrollment_absent': not os.path.lexists(enrollment),
    'cloudflare_selection': tunnel_selection(),
}))
"""
    with strict_ssh_transport(
        endpoint.host, identity_file=endpoint.identity_file,
        known_hosts_path=endpoint.known_hosts_file, port=endpoint.port,
    ):
        command = build_ssh_command(
            config.host, "root", remote_command=shlex.join([
                "python3", "-I", "-B", "-c", script, "cloudflare" if config.enable_cloudflare else "disabled",
            ]),
        )
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=60, check=True)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise ValueError("Cannot probe the target over pinned administrative SSH; verify it is reachable before build-on preflight") from None
    if len(result.stdout) > 4096:
        raise ValueError("Target platform response is oversized")
    try:
        value = json.loads(result.stdout)
    except (ValueError, RecursionError):
        raise ValueError("Cannot interpret the target's platform probe over pinned administrative SSH.") from None
    if (not isinstance(value, dict) or value.get("uid") != 0 or value.get("os") != "debian"
            or value.get("version") != "13" or value.get("architecture") != "x86_64"):
        raise ValueError("Build-on requires a Debian 13 x86-64 target and root SSH access.")
    if value.get("setup_pending") is not False:
        raise ValueError("The target has an unfinished setup operation. Inspect its setup-operation.json before converting.")
    if value.get("conversion_pending") is not False and not (
            retry_delivery and value.get("conversion_captured") is True):
        raise ValueError("The target has an unfinished or unreadable conversion snapshot. Inspect its build-conversion.json before converting.")
    schema = value.get("enrollment_schema")
    if (value.get("legacy_ssh") is not False or "enrollment_schema" not in value
            or (schema is not None and (type(schema) is not int or schema != 2))):
        raise ValueError("The target has legacy or unreadable build enrollment. Inspect its build-target state before converting.")
    if resume_bootstrap and (schema is not None or value.get("enrollment_absent") is not True
                             or value.get("conversion_snapshot_absent") is not True):
        raise ValueError("Bootstrap resume requires a target without enrollment or a conversion snapshot. "
                         "Inspect the retained target state before continuing.")
    if retry_delivery:
        if (schema != 2 or value.get("enrollment_ready") is not True
                or value.get("activation_pending") is not False
                or value.get("conversion_snapshot_absent") is not False):
            raise ValueError("Build setup retry requires existing target enrollment and conversion state "
                             "without an unfinished activation.")
        routing_digest = hashlib.sha256(encode_document(routing_for_config(config).document())).hexdigest()
        if value.get("routing_sha256") != routing_digest:
            raise ValueError("The target's installed serving policy differs from the build setup being retried.")
    if config.enable_cloudflare:
        selection = value.get("cloudflare_selection")
        if selection == "legacy":
            raise ValueError(
                "The target's legacy Cloudflare tunnel has no saved hostname selection. "
                "On the target, run sudo setup-cloudflare-tunnel --non-interactive --hostname DOMAIN "
                "with every intended hostname before converting."
            )
        if selection == "credentials_unavailable":
            raise ValueError("The target's Cloudflare tunnel credentials file is unavailable. "
                             "Restore the tunnel credentials on the target before converting.")
        if selection == "new" and not config.dry_run and not (sys.stdin.isatty() and sys.stdout.isatty()):
            raise ValueError("Initial Cloudflare tunnel setup needs an interactive terminal. "
                             "Rerun conversion from a terminal or configure the tunnel on the target first.")
        if selection not in ("new", "selected"):
            raise ValueError("Cannot validate the target's saved Cloudflare tunnel state. "
                             "Check /etc/cloudflared/tunnel-state.json before converting.")
    sources = config.effective_ssh_sources()
    if sources:
        observed = value.get("ssh_peer")
        if not isinstance(observed, list) or len(observed) != 1:
            raise ValueError("Cannot verify the controller's SSH source on the target")
        peer = ipaddress.ip_address(validate_network_ip(observed[0], "SSH setup peer"))
        networks = [ipaddress.ip_network(validate_network_ip_or_cidr(source, "SSH source"), strict=False)
                    for source in sources]
        if not any(peer in network for network in networks):
            raise ValueError(
                f"Target observes controller SSH source {peer}; include "
                f"--ssh-access-source {peer}/{peer.max_prefixlen} before deployment"
            )


def _plans(config: SetupConfig, destination: str, capabilities: object,
           principal: str, builder_host: str) -> list[Any]:
    sources = _prepare_sources(config.deploy_specs, destination)
    if not 1 <= len(sources) <= MAX_PLANS:
        raise ValueError(f"Build-on setup requires 1 to {MAX_PLANS} application destinations")
    plans = [prepare_delivery_plan(
        item.manifest, destination=item.destination, source=item.source,
        source_path=item.source_path, request_id=uuid.uuid4().hex,
        idempotency_key=uuid.uuid4().hex, target_enrollment=config.build_target_enrollment,
        target_principal=principal, builder_capabilities=capabilities,
        build_tools=item.build_tools, minimum_go=item.minimum_go,
        builder_host=builder_host, tags_sha256=item.tags_sha256,
    ) for item in sources]
    if len({item.deployment["application"] for item in plans}) != len(plans):
        raise ValueError("Build-on setup selects the same target application more than once")
    # The target rejects two live owners of one UDP port. Activate applications
    # without listeners first so one can release a port before another claims it.
    return sorted(plans, key=lambda plan: any(
        component.get("runtime", {}).get("public_udp") for component in plan.deployment["components"]
    ))


def _bootstrap_config(config: SetupConfig) -> SetupConfig:
    return SetupConfig(
        host=config.host, username=config.username, system_type="custom_steps",
        machine_type=config.machine_type, custom_steps="bootstrap_build_target",
        build_target_enrollment=config.build_target_enrollment, ssh_key=config.ssh_key,
        enable_cloudflare=config.enable_cloudflare, enable_ssl=config.enable_ssl,
        ssl_email=config.ssl_email,
        access_sources=config.effective_access_sources() or None,
        ssh_access_sources=config.ssh_access_sources,
    )


def _profile_config(config: SetupConfig) -> SetupConfig:
    profile = copy.deepcopy(config)
    profile.build_on = None
    profile.clear_build_on = False
    profile.artifact_deployments = True
    # Bootstrap already applied the explicit enrollment. The final profile owns
    # target maintenance throughout execution, so it must not reenroll inside it.
    profile.build_target_enrollment = None
    profile.disable_build_target = False
    return profile


def _conversion_inventory(config: SetupConfig, plans: list[Any]) -> dict[str, Any]:
    applications = []
    for plan in plans:
        application = plan.deployment["application"]
        root = config.build_target_enrollment["policy"]["applications"][application]["deployment_root"]
        applications.append(dict(application=application, deployment_root=root,
            revision=plan.request["source"]["revision"], request_id=plan.request["request_id"],
            required_tools=list(plan.required_tools), components=[
                {key: item[key] for key in ("name", "type", "domain", "path", "health") if key in item}
                for item in plan.deployment["components"]]))
    result = dict(schema=1, applications=applications, installed_state="captured_on_target_before_enrollment")
    print("  Conversion inventory: " + json.dumps(result))
    return result


def _make_room_for_attempt(host_root: str, operation: OperationRecord | None) -> None:
    """Retire older attempts, then refuse only if this target is still at its limit."""
    retired = retire_attempts(host_root, operation)
    if retired.retired:
        print(f"  Archived {retired.retired} older setup attempt(s) for this target and freed "
              f"{retired.freed_bytes / 1024**2:,.0f} MiB")
    if retired.kept_whole:
        print(f"  {retired.kept_whole} of them kept their sources and bundles in {host_root} "
              "because these could not be removed safely")
    for failure in retired.failures:
        print(f"  Could not archive {failure}")
    retained = count_retained_attempts(host_root)
    if retained >= MAX_RETAINED_ATTEMPTS:
        raise ValueError(
            f"{host_root} still holds {retained} setup attempts (limit {MAX_RETAINED_ATTEMPTS}) after automatic "
            "cleanup. Check the ownership and permissions of its directories, then rerun the setup"
        )


@contextmanager
def _prepared_attempt(config: SetupConfig, attempt: str, capabilities: object,
                      selected: Any, endpoint: SSHEndpoint) -> Iterator[tuple[list[Any], str]]:
    """Prepare replacement inputs and dispose them if they cannot be submitted."""
    from lib.agent.storage_inventory import _mounts
    from lib.builds.setup_sources import SourceCleanupUncertain

    try:
        source_root = os.path.join(attempt, "sources")
        _private_directory(source_root)
        plans = _plans(config, source_root, capabilities, endpoint.principal, selected.config.host)
        preflight_conversion_routes(endpoint, plans)
        inventory = _conversion_inventory(config, plans)
        descriptor = _open_private_directory(attempt)
        try:
            _check_workspace_capacity(descriptor, plans)
        finally:
            os.close(descriptor)
        storage = preflight_delivery_storage(config, selected, endpoint, plans)
        write_json_atomic(os.path.join(attempt, "storage.json"), storage, mode=0o600)
        write_json_atomic(os.path.join(attempt, "conversion.json"), inventory, mode=0o600)
        prepared = {"schema": 1, "plans": [asdict(plan) for plan in plans]}
        prepared_sha256 = hashlib.sha256(encode_document(prepared, maximum=MAX_PREPARED_BYTES)).hexdigest()
        write_json_atomic(os.path.join(attempt, "prepared.json"), prepared, mode=0o600)
        yield plans, prepared_sha256
    except SourceCleanupUncertain:
        # A source process group may still own files. Never infer safety from
        # age, process snapshots, or the absence of a remote setup guard.
        raise
    except BaseException:
        try:
            if any(mount == attempt or mount.startswith(attempt + "/") for mount in _mounts()):
                raise ValueError("Mounted preparation requires manual reconciliation")
            shutil.rmtree(attempt)
            descriptor = _open_private_directory(os.path.dirname(attempt))
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        except (OSError, ValueError):
            print("  Unsubmitted controller preparation retained; local cleanup could not be verified")
        raise


def _preview_builds(plans: list[DeliveryPlan], builder: str, host: str, cache: BuildCache | None) -> None:
    """Say which applications need a build, without checking a cached bundle's bytes."""
    building: dict[str, str] = {}
    for plan in plans:
        key, site = plan.reuse_key, site_name(plan.deployment)
        cached = cache.find(key) if cache is not None and key not in building else None
        revision, application = plan.request["source"]["revision"], plan.deployment["application"]
        if key in building:
            action = f"Reuse the build of {revision} for {building[key]}"
        elif cached is not None:
            action = f"Reuse the build of {revision} from {cached.describe()}"
        else:
            action = f"Build {revision} on {builder}"
            if key is not None:
                building[key] = site
                if cache is not None and cache.differs_only_in_tags(key):
                    print(f"  [DRY-RUN] {site} · {TAGS_CHANGED}")
        print(f"  [DRY-RUN] {action} and deliver {application} to {host}")


def _prune_cache(workspace: str) -> None:
    try:
        prune_build_cache(workspace, apply=True)
    except (OSError, ValueError) as error:
        print(f"  Could not clean up the build cache: {error}")


def _keep_builds(cache: BuildCache, plans: list[DeliveryPlan], delivery: DeliveryReceipt, delivery_root: str) -> None:
    """Cache new builds after the whole setup succeeded. Problems here never fail it."""
    by_request = {plan.request["request_id"]: plan for plan in plans}
    for item in delivery.applications:
        plan = by_request[item.request_id]
        if plan.reuse_key is None or item.reused_from is not None:
            continue
        build = FinishedBuild(os.path.join(delivery_root, f"artifact-{item.request_id}.bundle"),
                              item.artifact_sha256, item.artifact_size, item.request_id, site_name(plan.deployment))
        try:
            if not cache.keep(plan.reuse_key, build):
                print(f"  The build for {build.site} was not kept for reuse: too little free space")
        except (OSError, ValueError) as error:
            print(f"  The build for {build.site} was not kept for reuse: {error}")


def _cancel_interrupted_delivery(applications: list[dict[str, Any]], builder: BuildHostClient,
                                 target: BuildTargetClient, builder_endpoint: SSHEndpoint) -> None:
    """Confirm the builder outcome and cancel admissions before replacing IDs."""
    interrupted = next(item for item in applications
                       if item["local_status"] in {"building", "submitting", "activating"})
    if interrupted["local_status"] == "submitting":
        require_unadmitted_request(builder_endpoint, interrupted["request_id"])
    elif interrupted["local_status"] == "building":
        job = builder.status(interrupted["request_id"])
        expected_reason = REPLACEABLE_BUILD_FAILURES.get(job["state"])
        if (expected_reason is None or job["reason"] != expected_reason
                or any(job[key] != interrupted[key] for key in ("request_id", "project", "source"))):
            raise ValueError("The builder did not confirm the recorded build failed, expired, or was cancelled.")

    # The target cancels an admission itself when it rejects the release. Any
    # other state after an activation started needs an operator.
    states = {"completed": {"completed"}, "activating": {"cancelled"}}

    def verify(entry: dict[str, Any], admission: dict[str, Any]) -> None:
        if (any(admission[key] != entry[key] for key in (
                "operation_id", "generation", "application", "project", "source", "bindings_sha256"))
                or admission["input"] != {key: entry[key] for key in ("request_id", "request_sha256")}
                or admission["superseded"] or admission["state"] not in states.get(entry["local_status"], {"reserved", "cancelled"})):
            raise ValueError("The target did not confirm every recorded admission is unactivated and current.")

    admissions = []
    for entry in applications:
        admission = target.status(entry["operation_id"])
        verify(entry, admission)
        admissions.append(admission)
    for entry, admission in zip(applications, admissions, strict=True):
        if admission["state"] == "reserved":
            cancelled = target.cancel(entry["operation_id"])
            verify(entry, cancelled)
            if cancelled["state"] != "cancelled":
                raise ValueError("The target did not confirm cancellation of the previous admission.")


@contextmanager
def _setup_progress() -> Iterator[Callable[[str], None]]:
    """Keep the current stage visible even during a slow transfer or status call."""
    stop = Event()
    lock = Lock()
    started = updated = time.monotonic()
    stage = ""

    def report(message: str) -> None:
        nonlocal stage, updated
        with lock:
            stage, updated = message, time.monotonic()
            # An output consumer can close while guarded work still runs.
            with suppress(BrokenPipeError):
                print(f"  {message}", flush=True)

    def heartbeat() -> None:
        nonlocal updated
        while not stop.wait(1):
            with lock:
                observed = time.monotonic()
                if stage and observed - updated >= PROGRESS_INTERVAL:
                    with suppress(BrokenPipeError):
                        print(f"  Setup in progress ({int(observed - started)}s elapsed) · Last update: {stage}",
                              flush=True)
                    updated = observed

    worker = Thread(target=heartbeat, name="build-setup-progress", daemon=True)
    worker.start()
    try:
        yield report
    finally:
        stop.set()
        worker.join()


def run_build_setup(config: SetupConfig, *, apply_setup: Callable[..., int],
                    publish_profile: Callable[[], None] | None = None, resume_bootstrap: bool = False,
                    retry_delivery: bool = False, rebuild: bool = False) -> int:
    """Run under the caller's setup-target lock; selected builders never fall back.

    Preparation and capacity checks precede bootstrap. Possible target storage
    cleanup is independent of the guarded enrollment and delivery operations.
    Uncertain enrollment or delivery retains a durable guard and its exact inputs.
    ``rebuild`` ignores cached builds and replaces them once this setup succeeds.
    """
    validate_build_setup_selection(config)
    workspace = get_workspace_dir()
    cache = BuildCache(workspace)
    if resume_bootstrap and retry_delivery:
        raise ValueError("Choose bootstrap resume or retry after a failed build.")
    if resume_bootstrap or retry_delivery:
        if config.dry_run:
            raise ValueError("Build setup recovery cannot be used with --dry-run.")
        journal = build_setup_journal_path(config.host, workspace=workspace)
        if not os.path.lexists(journal):
            raise ValueError("No unfinished build setup was found.")
    else:
        journal = require_no_pending_build_setup(config.host, workspace=workspace)
    selected = resolve_saved_builder(config.build_on)
    endpoint = resolve_target_endpoint(config)

    with _setup_progress() as report, ExitStack() as stack:
        report(f"Checking selected builder {selected.config.host} and target {config.host}")
        stack.enter_context(reuse_strict_root_connection(
            endpoint.host, identity_file=endpoint.identity_file,
            known_hosts_path=endpoint.known_hosts_file, port=endpoint.port,
            enrolled_public_key=endpoint.enrolled_public_key,
        ))
        builder = stack.enter_context(BuildHostClient(
            **selected.endpoint.connection_kwargs(), timeout=900, reuse_connection=True,
            enrolled_public_key=selected.endpoint.enrolled_public_key,
        ))
        target = stack.enter_context(BuildTargetClient(
            **endpoint.connection_kwargs(), timeout=900, reuse_connection=True,
            enrolled_public_key=endpoint.enrolled_public_key,
        ))
        capabilities = builder.capabilities()
        if retry_delivery:
            _preflight_target(config, endpoint, retry_delivery=True)
        elif not resume_bootstrap:
            _preflight_target(config, endpoint)
        _private_directory(workspace)
        if config.dry_run:
            report("[DRY-RUN] Preparing pinned build sources and checking storage")
            with tempfile.TemporaryDirectory(prefix="basaltwater-build-preflight-", dir=workspace) as temporary:
                plans = _plans(config, temporary, capabilities, endpoint.principal, selected.config.host)
                preflight_conversion_routes(endpoint, plans)
                _conversion_inventory(config, plans)
                descriptor = _open_private_directory(temporary)
                try:
                    _check_workspace_capacity(descriptor, plans)
                finally:
                    os.close(descriptor)
                preflight_delivery_storage(config, selected, endpoint, plans)
                _preview_builds(plans, selected.config.host, config.host, None if rebuild else cache)
                print("  [DRY-RUN] Would bootstrap enrollment, reserve all, build/stage all, then apply saved profile")
            return 0

        host_root = os.path.dirname(journal)
        _private_directory(os.path.dirname(host_root))
        _private_directory(host_root)
        with OperationStateStore(journal).ownership() as store:
            operation = store.load()
            # Recovery must not turn an interrupted forced build into a cache hit.
            # This choice belongs to the attempt, never the saved host profile.
            if operation is not None and operation.context.get("rebuild") is True:
                rebuild = True
            profile_sha256 = hashlib.sha256(json.dumps(
                config.to_remote_args(), separators=(",", ":"), ensure_ascii=True,
            ).encode()).hexdigest()
            delivery_attempt = None
            resume_delivery = None
            if retry_delivery and operation is not None:
                delivery_attempt = load_delivery_attempt(
                    journal, operation, builder=selected.config.host, profile_sha256=profile_sha256,
                )
                if delivery_attempt is not None:
                    active = next((entry for entry in delivery_attempt[1].context["applications"]
                                   if entry["status"] == "building"), None)
                    if active is not None:
                        job = builder.status(active["request_id"])
                        if job["state"] in REPLACEABLE_BUILD_FAILURES:
                            delivery_attempt = None
            if resume_bootstrap:
                if operation is None:
                    raise ValueError("No unfinished build setup was found for bootstrap resume.")
                attempt, plans = load_bootstrap_attempt(
                    journal, operation, host=config.host, builder=selected.config.host, profile_sha256=profile_sha256,
                )
                for plan in plans:
                    bindings = authorize_target_deployment(
                        config.build_target_enrollment["policy"], principal=endpoint.principal,
                        application=plan.deployment["application"], request=plan.request, deployment=plan.deployment,
                    )["bindings"]
                    routes = [{key: component[key] for key in ("name", "type", "domain", "path")}
                              for component in bindings["components"]]
                    BuildDeliveryController._preflight(plan, capabilities, bindings | {"routes": routes})
                _preflight_target(config, endpoint, resume_bootstrap=True)
                preflight_conversion_routes(endpoint, plans)
                descriptor = _open_private_directory(attempt)
                try:
                    _check_workspace_capacity(descriptor, plans)
                finally:
                    os.close(descriptor)
                preflight_delivery_storage(config, selected, endpoint, plans)
                context = dict(operation.context)
                if rebuild:
                    context["rebuild"] = True
                if operation.phase == "recovery_required":
                    operation = store.transition(operation.operation_id, "bootstrapping", context=context,
                                                 expected_record=operation)
                print(f"  Resuming build setup {operation.operation_id} with its original pinned inputs")
            elif delivery_attempt is not None:
                plans, resume_delivery = delivery_attempt
                context = dict(operation.context)
                if rebuild:
                    context["rebuild"] = True
                attempt = context["attempt"]
                if operation.phase == "recovery_required":
                    operation = store.transition(operation.operation_id, "delivering", context=context,
                                                 expected_record=operation)
                report("Resuming delivery with the original pinned inputs and reservation IDs")
            else:
                if operation is not None and not retry_delivery:
                    raise BuildSetupRecoveryRequired(journal)
                if retry_delivery:
                    if operation is None:
                        raise ValueError("No unfinished build setup was found.")
                    applications = load_retryable_delivery(
                        journal, operation, builder=selected.config.host, profile_sha256=profile_sha256,
                    )
                _make_room_for_attempt(host_root, operation)
                _prune_cache(workspace)
                attempt = os.path.join(host_root, uuid.uuid4().hex)
                _private_directory(attempt)
                report("Preparing pinned build sources and checking storage")
                with _prepared_attempt(config, attempt, capabilities, selected, endpoint) as (plans, prepared_sha256):
                    context = {
                        "schema": 1, "attempt": attempt, "host": config.host,
                        "builder": selected.config.host, "profile_sha256": profile_sha256,
                        "prepared_sha256": prepared_sha256,
                    }
                    if rebuild:
                        context["rebuild"] = True
                    if retry_delivery:
                        # The old attempt stays authoritative until the replacement
                        # passes preflight and cancellation has been confirmed.
                        _cancel_interrupted_delivery(applications, builder, target, selected.endpoint)
                if retry_delivery:
                    operation = store.transition(
                        operation.operation_id, "delivering", context=context, expected_record=operation,
                    )
                    print("  Retrying build setup on the enrolled target with newly pinned sources")
                else:
                    operation = store.begin("build_setup", config.host, "bootstrapping", context=context)
            phase = "delivering" if retry_delivery else "bootstrapping"
            try:
                if not retry_delivery:
                    report("Preparing target enrollment for the selected builder")
                    with strict_ssh_transport(
                        endpoint.host, identity_file=endpoint.identity_file,
                        known_hosts_path=endpoint.known_hosts_file, port=endpoint.port,
                    ):
                        bootstrap_result = apply_setup(_bootstrap_config(config))
                    if bootstrap_result != 0:
                        raise RuntimeError("Target enrollment bootstrap did not finish")
                    store.transition(operation.operation_id, "delivering", context=context)
                    phase = "delivering"
                delivery_root = os.path.join(attempt, "delivery")
                _private_directory(delivery_root)
                controller = BuildDeliveryController(
                    builder=builder, target=target, workspace=delivery_root, progress=report,
                    observe_queue=lambda timeout: observe_builder_queue(selected.endpoint, timeout),
                    recover_stage=lambda plan, size: recover_stage_storage(config, endpoint, plan.request, size),
                    renew_stage=lambda entries: _renew_staging_reservations(endpoint, entries),
                    cache=None if rebuild else cache,
                )
                delivery = controller.deliver(plans, **({"resume": resume_delivery} if resume_delivery else {}))
                expected = [{key: getattr(item, key) for key in (
                    "application", "operation_id", "generation", "artifact_sha256",
                )} for item in delivery.applications]
                context.update(delivery_receipt=delivery.receipt_path, expected_releases=expected)
                profile_operation = store.transition(operation.operation_id, "profile_applying", context=context)
                phase = "profile_applying"
                report("Applying the final target profile")
                with strict_ssh_transport(
                    endpoint.host, identity_file=endpoint.identity_file,
                    known_hosts_path=endpoint.known_hosts_file, port=endpoint.port,
                ):
                    profile_result = apply_setup(_profile_config(config), expected_releases=expected)
                if profile_result != 0:
                    raise RuntimeError("Final artifact profile setup did not finish")
                record_setup_success(attempt, profile_operation)
                if publish_profile is not None:
                    # Never expose the prior controller profile for replay
                    # after clearing the guard for a completed conversion.
                    phase = "profile_saving"
                    publish_profile()
                store.complete(operation.operation_id)
                print(f"  Remote-build setup complete; retained evidence: {attempt}")
            except BaseException as error:
                # Never copy exception text: it can include credentials, source
                # commands or remote output. Preserve a bounded diagnostic code.
                diagnostic = error.__cause__ if isinstance(error, DeliveryRecoveryRequired) else error
                ssh_failed = isinstance(diagnostic, (BuildHostConnectionError, TargetConnectionError, SSHControlError))
                build_failure = error.build_failure if isinstance(error, DeliveryRecoveryRequired) else None
                stage_failure = diagnostic.target_stage_failure if isinstance(diagnostic, DeliveryStepError) else None
                if isinstance(diagnostic, StagingRecoveryConflict):
                    stage_failure = "staging_evidence_conflict"
                elif (stage_failure is None and isinstance(error, DeliveryRecoveryRequired)
                        and error.staging_retryable and phase == "delivering"):
                    stage_failure = "staging_interrupted"
                build_wait_interrupted = isinstance(error, DeliveryRecoveryRequired) and error.build_retryable
                rejected = isinstance(diagnostic, DeliveryStepError) and diagnostic.service_code == RELEASE_REJECTED
                failure = ("storage_exhausted" if isinstance(error, OSError) and error.errno == 28
                           else "interrupted" if isinstance(error, (KeyboardInterrupt, SystemExit))
                           else build_failure.reason if build_failure is not None
                           else RELEASE_REJECTED if rejected
                           else "build_wait_interrupted" if build_wait_interrupted
                           else stage_failure if stage_failure is not None
                           else "ssh_connection_failed" if ssh_failed
                           else "operation_failed")
                try:
                    write_json_atomic(os.path.join(attempt, "failure.json"),
                                      {"schema": 1, "phase": phase, "failure": failure}, mode=0o600)
                except OSError:
                    pass
                try:
                    store.transition(operation.operation_id, "recovery_required", status="recovery_required", context=context)
                except BaseException:
                    pass
                if ssh_failed or isinstance(diagnostic, (DeliveryStepError, StagingRecoveryConflict)):
                    print(f"  {diagnostic}")
                if rejected:
                    print(f"  On the target ({config.host}), find out why with")
                    print("    sudo journalctl -u 'app-*' -u 'basaltwater-release-check-*' -n 60 --no-pager")
                if build_failure is not None:
                    print(f"  {build_failure}")
                    if build_failure.state == "expired":
                        print(f"  On the builder ({selected.config.host}), inspect the worker with")
                        print("    sudo journalctl -u basaltwater-build-host.service -n 40 --no-pager")
                    else:
                        print(f"  On the builder ({selected.config.host}), inspect the log with")
                        print(f"    sudo tail -n 12 /var/lib/basaltwater/build-host/logs/{build_failure.request_id}.log")
                        print("  If that log is missing, the builder stopped before running the build. An older "
                              "Basaltwater on the builder can refuse a manifest this controller accepts; "
                              "update it, then retry.")
                raise BuildSetupRecoveryRequired(journal, phase=phase, failure=failure) from None
            _keep_builds(cache, plans, delivery, delivery_root)
            return 0

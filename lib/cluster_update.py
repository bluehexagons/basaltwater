"""Rolling update helpers for ordered multi-node maintenance."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import secrets
import shlex
import socket
import subprocess
import time
from dataclasses import asdict, dataclass
from typing import Optional

from lib.atomic_io import parse_json, write_json_atomic
from lib.cache import load_setup_command
from lib.config import SetupConfig
from lib.debian_rolling_update import DEBIAN_RELEASES, DEBIAN_UPDATE_BLOCKED, debian_update_command
from lib.operation_state import OperationStateStore
from lib.proxmox.ha import HA_STATUS_COMMAND, HAMaintenanceState, parse_ha_maintenance
from lib.proxmox.hosts import ProxmoxHost
from lib.proxmox.maintenance import ProxmoxMaintenanceReport, collect_maintenance_report
from lib.proxmox.preflight import (
    PROXMOX_PACKAGE_POLICY_COMMAND, PROXMOX_QUORUM_COMMAND, parse_proxmox_package_policy,
    require_proxmox_reboot_quorum,
)
from lib.remote_utils import run
from lib.setup_common import prepare_validated_runtime_config
from lib.setup_reboot import _REMOTE_HOST_RESTART, _restart_job_failed, _validated_boot_id
from lib.ssh_utils import build_ssh_command, ssh_batch_mode, ssh_process_timeout, workspace_pinned_ssh
from lib.validation import validate_network_ip
from lib.validators import validate_host
from lib.workspace import get_workspace_dir, set_workspace_dir


_SSH_POLL_INTERVAL = 5
_DEBIAN_INSTALL_TIMEOUT = 3600
_HA_WAIT_TIMEOUT = 1800
# Wait for systemd's initial transaction before looking for a new boot ID.
# The role-specific audit checks health separately, including degraded states.
_BOOT_ID_COMMAND = "systemctl is-system-running --wait >/dev/null; cat /proc/sys/kernel/random/boot_id"
# A node on another version exits with EX_UNAVAILABLE. Its patch run uploads
# this version and repeats these checks before upgrading packages.
_PROXMOX_RELEASE_CHECK = """import os, sys
sys.path.insert(0, '/opt/basaltwater')
try:
    from lib.proxmox.preflight import check_proxmox_installation, check_proxmox_package_state, check_proxmox_upgrade_candidate
except ImportError:
    sys.exit(os.EX_UNAVAILABLE)
try:
    check_proxmox_installation()
    check_proxmox_package_state()
    check_proxmox_upgrade_candidate()
except (OSError, RuntimeError, ValueError) as exc:
    sys.exit(str(exc))
"""


@dataclass
class ClusterUpdateResult:
    target: str
    host: Optional[str]
    status: str
    details: str = ""
    reboot_required: bool = False
    rebooted: bool = False


@dataclass(frozen=True)
class _UpdateTarget:
    name: str
    config: SetupConfig
    fingerprint: str
    debian_codename: str | None
    ha_node: str | None = None


_RESUMABLE_HA_PHASES = {
    "pending": (None, "draining", "drained"),
    "patch-failed": ("drained",),
    "patched": ("drained", "releasing", "released"),
    "rebooted": ("drained", "releasing", "released"),
    "complete": ("released",),
}


def _ssh_result(
    config: SetupConfig,
    remote_command: str,
    *,
    connect_timeout: int = 5,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    batch_mode = ssh_batch_mode()
    process_timeout = timeout if timeout is not None else ssh_process_timeout(30, batch_mode=batch_mode)
    with workspace_pinned_ssh(config.host if config.hosted_node else None):
        return run(
            build_ssh_command(
                config.host,
                "root",
                config.ssh_key,
                remote_command=remote_command,
                batch_mode=batch_mode,
                connect_timeout=connect_timeout,
                server_alive_interval=connect_timeout,
            ),
            capture_output=True,
            text=True,
            check=False,
            timeout=process_timeout,
            preserve_terminal=not batch_mode,
        )


def _maintenance_report(target: str, config: SetupConfig) -> ProxmoxMaintenanceReport:
    """Collect the shared Proxmox safety report for a saved setup target."""
    return collect_maintenance_report(
        ProxmoxHost(
            name=target,
            address=config.host,
            user="root",
            ssh_key=config.ssh_key,
        )
    )


def _maintenance_errors(report: ProxmoxMaintenanceReport) -> str:
    return "; ".join(report.errors) or "unknown maintenance preflight failure"


def _command_error(result: subprocess.CompletedProcess[str], message: str) -> RuntimeError:
    # Keep SSH and package logs out of the durable controller checkpoint.
    if result.stderr:
        print(result.stderr.strip())
    return RuntimeError(f"{message} (exit {result.returncode})")


def _failure_message(exc: BaseException) -> str:
    # Subprocess exceptions can include the full command, SSH options and script.
    if isinstance(exc, subprocess.TimeoutExpired):
        return "Remote command timed out"
    if isinstance(exc, subprocess.SubprocessError):
        return "Remote command failed"
    return str(exc) or type(exc).__name__


def _debian_probe(config: SetupConfig, action: str, codename: str = "") -> tuple[str, int | None, bool]:
    result = _ssh_result(config, debian_update_command(action, codename), timeout=90)
    if result.returncode:
        raise _command_error(result, "Debian health or package check failed")
    try:
        report = parse_json(result.stdout)
        release, packages, reboot_required = (report[key] for key in ("codename", "packages", "reboot_required"))
        if (release not in DEBIAN_RELEASES or (codename and codename != release)
                or type(reboot_required) is not bool
                or (action == "plan" and (type(packages) is not int or packages < 0))
                or (action == "health" and packages is not None)):
            raise ValueError("Unexpected Debian probe fields")
    except (TypeError, ValueError, KeyError) as exc:
        raise RuntimeError("Invalid Debian probe response") from exc
    return release, packages, reboot_required


def _print_package_preview(target: str, config: SetupConfig) -> None:
    installed = candidate = None
    try:
        result = _ssh_result(config, PROXMOX_PACKAGE_POLICY_COMMAND)
    except (OSError, subprocess.SubprocessError):
        pass
    else:
        if result.returncode == 0:
            installed, candidate = parse_proxmox_package_policy(result.stdout or "")
    print(
        f"  {target} [{config.host}] pve-manager (cached APT) — "
        f"installed {installed or 'unavailable'}, candidate {candidate or 'unavailable'}"
    )


_POLICY_PROBE = """import json, os, re, stat
def read(path, required=False):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        if required:
            raise
        return ''
    with os.fdopen(fd) as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError('unsafe policy file')
        value = stream.read(1048577)
    if len(value) > 1048576:
        raise ValueError('policy file too large')
    return value
ha = read('/etc/pve/ha/resources.cfg')
storage = read('/etc/pve/storage.cfg', required=True)
ceph = read('/etc/pve/ceph.conf') or read('/etc/ceph/ceph.conf')
print(json.dumps({'ha': any(line.strip() and not line.lstrip().startswith('#') for line in ha.splitlines()),
                  'ceph': bool(ceph) or bool(re.search(r'(?m)^\\s*(?:rbd|cephfs)\\s*:', storage))}))
"""


def _rolling_policy(config: SetupConfig, *, allow_ha: bool = False) -> bool:
    """Detect HA and reject topologies outside the selected workflow."""
    result = _ssh_result(config, "python3 -c " + shlex.quote(_POLICY_PROBE))
    if result.returncode != 0:
        raise RuntimeError("Could not establish HA/Ceph maintenance policy")
    try:
        policy = parse_json(result.stdout)
    except (ValueError, TypeError) as exc:
        raise RuntimeError("Invalid HA/Ceph policy probe") from exc
    if not isinstance(policy, dict) or set(policy) != {"ha", "ceph"} or any(type(value) is not bool for value in policy.values()):
        raise RuntimeError("Invalid HA/Ceph policy probe")
    if policy["ceph"]:
        raise RuntimeError("Ceph requires operator-managed maintenance")
    if policy["ha"] and not allow_ha:
        raise RuntimeError("HA requires explicit --ha-maintenance or operator-managed maintenance")
    return policy["ha"]


def _preflight(
    target: str, config: SetupConfig, *, evacuated: bool = True, ha_mode: bool = False,
) -> ProxmoxMaintenanceReport:
    report = _maintenance_report(target, config)
    if not report.healthy:
        raise RuntimeError("Maintenance preflight failed: " + _maintenance_errors(report))
    if evacuated and not report.reboot_safe:
        raise RuntimeError("Evacuate or shut down guests before updating: " + "; ".join(report.reboot_blockers()))
    if ha_mode:
        if not report.clustered or not _rolling_policy(config, allow_ha=True):
            raise RuntimeError("Proxmox HA topology changed during maintenance")
    else:
        _rolling_policy(config)
    if (evacuated or ha_mode) and report.clustered:
        result = _ssh_result(config, PROXMOX_QUORUM_COMMAND)
        if result.returncode:
            raise _command_error(result, "Could not confirm Proxmox reboot quorum")
        require_proxmox_reboot_quorum(result.stdout or "")
    return report


def _update_health(target: _UpdateTarget, *, evacuated: bool) -> bool:
    if target.debian_codename:
        return _debian_probe(target.config, "health", target.debian_codename)[2]
    report = _preflight(
        target.name, target.config, evacuated=evacuated or target.ha_node is not None,
        ha_mode=target.ha_node is not None,
    )
    if target.ha_node and (report.node_name != target.ha_node
                           or not _ha_status(target.config, target.ha_node).drained):
        raise RuntimeError("Native HA drain is no longer verified")
    return report.reboot_required is True


def _ha_status(config: SetupConfig, node: str, *, timeout: float = 30) -> HAMaintenanceState:
    result = _ssh_result(config, HA_STATUS_COMMAND, timeout=timeout)
    if result.returncode:
        raise _command_error(result, "Could not read native HA status")
    return parse_ha_maintenance(result.stdout or "", node)


def _ha_request(target: _UpdateTarget, action: str) -> None:
    command = shlex.join(["ha-manager", "crm-command", "node-maintenance", action, target.ha_node])
    result = _ssh_result(target.config, command, timeout=30)
    if result.returncode:
        raise _command_error(result, f"Native HA maintenance {action} request failed")


def _wait_for_ha(target: _UpdateTarget, *, drained: bool, timeout: int = _HA_WAIT_TIMEOUT) -> None:
    deadline = time.monotonic() + timeout
    last_error = None
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            state = _ha_status(target.config, target.ha_node, timeout=min(30, remaining))
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            last_error = exc
        else:
            reached = state.drained if drained else state.available
            if reached:
                return
            last_error = None
        time.sleep(min(_SSH_POLL_INTERVAL, max(0, deadline - time.monotonic())))
    transition = "evacuation" if drained else "return to scheduling"
    detail = f": {_failure_message(last_error)}" if last_error else ""
    raise RuntimeError(f"Timed out waiting for Proxmox HA to confirm {transition}{detail}")


def _require_ha_start(report: ProxmoxMaintenanceReport, state: HAMaintenanceState) -> None:
    if report.node_name != state.node or not state.available:
        raise RuntimeError("Node is already in HA maintenance or transitioning")
    if report.locked_guests:
        raise RuntimeError("Inspect guest locks before entering HA maintenance")
    running = {f"{'vm' if guest.guest_type == 'vm' else 'ct'}:{guest.vmid}"
               for guest in report.running_guests}
    if running - state.local_services:
        raise RuntimeError("Shut down or evacuate non-HA guests before entering HA maintenance")


def _begin_ha(target: _UpdateTarget, node: dict, checkpoint) -> None:
    stage = node.get("ha_phase")
    if stage is None:
        report = _preflight(target.name, target.config, evacuated=False, ha_mode=True)
        _require_ha_start(report, _ha_status(target.config, target.ha_node))
        node["ha_phase"] = "enabling"
        checkpoint()
        print(f"  Requesting native HA maintenance for {target.ha_node}", flush=True)
        _ha_request(target, "enable")
        node["ha_phase"] = "draining"
        checkpoint()
    if node.get("ha_phase") == "draining":
        _wait_for_ha(target, drained=True)
        node["ha_phase"] = "drained"
        checkpoint()


def _finish_ha(target: _UpdateTarget, node: dict, checkpoint) -> None:
    if node["ha_phase"] == "drained":
        node["ha_phase"] = "disabling"
        checkpoint()
        print(f"  Returning {target.ha_node} to native HA scheduling", flush=True)
        _ha_request(target, "disable")
        node["ha_phase"] = "releasing"
        checkpoint()
    _wait_for_ha(target, drained=False)
    if node["ha_phase"] == "releasing":
        node["ha_phase"] = "released"
        checkpoint()


def _read_boot_id(config: SetupConfig, timeout: float) -> str | None:
    result = _ssh_result(config, _BOOT_ID_COMMAND, timeout=timeout)
    return _validated_boot_id(result.stdout or "") if result.returncode == 0 else None


def _reboot_and_wait(config: SetupConfig, timeout: int, *, evacuated_ha: bool = False) -> None:
    deadline = time.monotonic() + timeout
    old_boot_id = _read_boot_id(config, min(15, timeout))
    if old_boot_id is None:
        raise RuntimeError(f"Could not read the boot ID on {config.host} before reboot")
    unit = f"basaltwater-rolling-reboot-{secrets.token_hex(6)}"
    reboot_command = [
        "/usr/bin/systemd-run", "--quiet", "--unit", unit, "--on-active=2s",
        "/usr/bin/python3", "-IB", "-c", _REMOTE_HOST_RESTART,
    ]
    if evacuated_ha:
        reboot_command.append("--evacuated-ha")
    elif config.system_type == "server_proxmox":
        reboot_command.append("--rolling-proxmox")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise RuntimeError(f"Reboot deadline expired before requesting restart on {config.host}")
    requested = _ssh_result(config, shlex.join(reboot_command), connect_timeout=15, timeout=min(30, remaining))
    if requested.returncode:
        raise _command_error(requested, f"{config.host} rejected the reboot request")
    print(f"  Restart scheduled on {config.host} as {unit}.service", flush=True)

    while (remaining := deadline - time.monotonic()) > 0:
        try:
            new_boot_id = _read_boot_id(config, min(15, remaining))
        except (OSError, subprocess.SubprocessError):
            new_boot_id = None
        if new_boot_id and new_boot_id != old_boot_id:
            return
        remaining = deadline - time.monotonic()
        if new_boot_id == old_boot_id and remaining > 0 and _restart_job_failed(
            config, unit, timeout=remaining, ssh_result=_ssh_result,
        ):
            raise RuntimeError(f"Reboot job failed on {config.host}. Inspect journalctl -u {unit}.service")
        time.sleep(min(_SSH_POLL_INTERVAL, max(0, deadline - time.monotonic())))
    raise RuntimeError(f"{config.host} did not return with a new boot ID within {timeout} seconds. "
                       f"Inspect journalctl -u {unit}.service on the target")


def _print_summary(results: list[ClusterUpdateResult]) -> None:
    print()
    print("=" * 60)
    print("Rolling update summary")
    print("=" * 60)
    for result in results:
        extras: list[str] = []
        if result.reboot_required:
            extras.append("reboot-required")
        if result.rebooted:
            extras.append("rebooted")
        suffix = f" ({', '.join(extras)})" if extras else ""
        detail = f" - {result.details}" if result.details else ""
        host = result.host or "-"
        print(f"{result.status.upper():<9} {result.target} [{host}]{suffix}{detail}")
    print("=" * 60)


def _remote_identity(host: str) -> str:
    """Compare saved addresses without DNS lookups or SSH connections."""
    name = host.lower().removesuffix(".")
    if name in {"localhost", "localhost.localdomain", "ip6-localhost"} or name.endswith(".localhost"):
        raise ValueError("Rolling updates require remote targets")
    try:
        address = ipaddress.ip_address(validate_network_ip(name))
    except ValueError:
        if not validate_host(host):
            raise ValueError("Invalid saved rolling-update host") from None
        # SSH can interpret short or octal IPv4 strings as numeric addresses.
        try:
            address = ipaddress.IPv4Address(socket.inet_aton(name))
        except OSError:
            return name
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    if address.is_loopback or address.is_unspecified:
        raise ValueError("Rolling updates require remote targets")
    return str(address)


def run_cluster_update(
    targets: list[str], *, workspace: Optional[str] = None,
    dry_run: bool = False, reboot_timeout: int = 300, resume: bool = False,
    include_debian: bool = False, ha_maintenance: bool = False,
) -> int:
    if workspace:
        set_workspace_dir(workspace)
    if type(reboot_timeout) is not int or reboot_timeout <= 0:
        raise ValueError("--reboot-timeout must be positive")
    if not targets or len(targets) != len(set(targets)) or len(targets) > 100:
        raise ValueError("Supply 1–100 unique rolling-update targets")
    if dry_run and resume:
        raise ValueError("--resume cannot be combined with --dry-run")

    # Resolve the entire batch before contacting any machine.
    selected = []
    identities = set()
    results = []
    for target in targets:
        config = None
        try:
            config = load_setup_command(target, require_unique=True)
            if config is None:
                raise ValueError("No saved setup command found")
            identities.add(_remote_identity(config.host))
            if config.system_type != "server_proxmox" and not include_debian:
                raise ValueError("Rolling updates require remote server_proxmox configurations")
            selected.append((target, config))
        except (ValueError, RuntimeError, OSError) as exc:
            results.append(ClusterUpdateResult(target, config.host if config else None, "failed", str(exc)))
    if results:
        print("Preflight failed; no systems were changed.")
        _print_summary(results)
        return 1
    if len(identities) != len(targets):
        raise ValueError("Rolling-update targets must resolve to distinct hosts")

    prepared: list[_UpdateTarget] = []
    for target, config in selected:
        try:
            config.dry_run = dry_run
            fingerprint_data = json.dumps(config.to_dict(), sort_keys=True)
            debian_codename = None
            ha_node = None
            if config.system_type == "server_proxmox":
                prepare_validated_runtime_config(config, workspace)
                if dry_run:
                    _print_package_preview(target, config)
                if ha_maintenance and _rolling_policy(config, allow_ha=True):
                    report = _preflight(target, config, evacuated=False, ha_mode=True)
                    ha_node = report.node_name
                    if not ha_node:
                        raise RuntimeError("Could not identify HA node")
                    state = _ha_status(config, ha_node)
                    if not resume:
                        _require_ha_start(report, state)
                    if dry_run:
                        print(f"  Would drain {ha_node} through Proxmox HA before updating")
                    fingerprint_data += f"\nProxmox HA {ha_node}"
                else:
                    _preflight(target, config, evacuated=not resume)
                if include_debian:
                    command = shlex.join(["/usr/bin/python3", "-IB", "-c", _PROXMOX_RELEASE_CHECK])
                    probe = _ssh_result(config, command, timeout=90)
                    if probe.returncode == os.EX_UNAVAILABLE:
                        print(f"  Warning: {target} [{config.host}] runs a different Basaltwater version. "
                              "Its update will check the Proxmox release and package state first.")
                    elif probe.returncode:
                        raise _command_error(probe, "Proxmox release or package state check failed")
            else:
                debian_codename, packages, reboot = _debian_probe(config, "health" if resume else "plan")
                fingerprint_data += f"\nDebian {debian_codename}"
                if dry_run:
                    pending = ", reboot required" if reboot else ""
                    print(f"  {target} [{config.host}] Debian {DEBIAN_RELEASES[debian_codename]} ({debian_codename}), "
                          f"{packages} package(s) from cached APT{pending}")
            fingerprint = hashlib.sha256(fingerprint_data.encode()).hexdigest()
            prepared.append(_UpdateTarget(target, config, fingerprint, debian_codename, ha_node))
        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
            results.append(ClusterUpdateResult(target, config.host, "failed", _failure_message(exc)))
    if len(prepared) != len(targets):
        print("Preflight failed; no systems were changed.")
        _print_summary(results)
        return 1

    from basaltwater import _execute_patch_config

    if dry_run:
        statuses = [_execute_patch_config(target.config) for target in prepared if not target.debian_codename]
        return int(any(statuses))

    store = OperationStateStore(os.path.join(get_workspace_dir(), "cluster-update.json"))
    nodes = [dict(target=target.name, host=target.config.host, fingerprint=target.fingerprint, phase="pending",
                  result=asdict(ClusterUpdateResult(target.name, target.config.host, "pending")))
             for target in prepared]
    try:
        previous = store.load()
        if resume:
            if (previous is None or previous.operation_type != "cluster-update"
                    or previous.resource != "ordered-nodes"):
                raise ValueError("No rolling-update checkpoint to resume")
            saved = previous.context.get("nodes")
            if (previous.phase not in {"prepared", "updating", "stopped", "resuming"}
                    or not isinstance(saved, list) or len(saved) != len(nodes)):
                raise ValueError("Invalid rolling-update checkpoint")
            unfinished = False
            for target, expected, node in zip(prepared, nodes, saved):
                if not isinstance(node, dict) or any(node.get(key) != expected[key] for key in ("target", "host", "fingerprint")):
                    raise ValueError("Resume requires the original ordered targets and unchanged saved configurations")
                phase = node.get("phase")
                if not isinstance(phase, str) or phase not in _RESUMABLE_HA_PHASES:
                    raise ValueError("Interrupted mutation requires manual recovery before resume; inspect cluster-update.json")
                if node.get("ha_phase") not in (_RESUMABLE_HA_PHASES[phase] if target.ha_node else (None,)):
                    raise ValueError("Uncertain HA maintenance transition; inspect native HA state and cluster-update.json")
                if unfinished and (phase != "pending" or node.get("ha_phase") is not None):
                    raise ValueError("Invalid rolling-update checkpoint order")
                unfinished = phase != "complete"
                try:
                    result = ClusterUpdateResult(**node["result"])
                except (TypeError, KeyError) as exc:
                    raise ValueError("Invalid rolling-update result checkpoint") from exc
                if result.target != node["target"] or result.host != node["host"]:
                    raise ValueError("Invalid rolling-update result identity")
                if (result.status not in ("pending", "failed", "skipped", "updated")
                        or not isinstance(result.details, str)
                        or type(result.reboot_required) is not bool or type(result.rebooted) is not bool):
                    raise ValueError("Invalid rolling-update result fields")
                if ((phase == "complete") != (result.status == "updated")
                        or (result.rebooted and phase not in {"complete", "rebooted"})):
                    raise ValueError("Inconsistent rolling-update phase and result")
            nodes = saved
            record = store.transition(previous.operation_id, "resuming", expected_record=previous)
        else:
            record = store.begin("cluster-update", "ordered-nodes", "prepared", context={"nodes": nodes})

        def checkpoint():
            store.transition(record.operation_id, "updating", context={"nodes": nodes})

        results = [ClusterUpdateResult(**node["result"]) for node in nodes]
        for index, (target, node, result) in enumerate(zip(prepared, nodes, results)):
            if node["phase"] == "complete":
                continue
            if node["phase"] == "rebooted":
                # Manual recovery records a verified reboot by changing only the phase.
                result.reboot_required = result.rebooted = True
            try:
                if target.ha_node and node.get("ha_phase") in {"releasing", "released"}:
                    _finish_ha(target, node, checkpoint)
                    result.status = "updated"
                    result.details = "Host update and HA release verified"
                    node["phase"] = "complete"
                    node["result"] = asdict(result)
                    checkpoint()
                    continue
                if target.ha_node:
                    _begin_ha(target, node, checkpoint)
                    if node["phase"] == "rebooted":
                        _wait_for_ha(target, drained=True, timeout=120)
                _update_health(target, evacuated=node["phase"] != "rebooted")
                if node["phase"] in {"pending", "patch-failed"}:
                    node["phase"] = "patching"
                    checkpoint()
                    print(f"Updating {target.name} [{target.config.host}]", flush=True)
                    if target.debian_codename:
                        command = debian_update_command("apply", target.debian_codename)
                        applied = _ssh_result(target.config, command, timeout=_DEBIAN_INSTALL_TIMEOUT)
                        if applied.returncode:
                            if applied.returncode == DEBIAN_UPDATE_BLOCKED:
                                node["phase"] = "patch-failed"
                            if applied.stdout:
                                print(applied.stdout.strip())
                            raise _command_error(applied, "Debian package update failed")
                    elif _execute_patch_config(target.config) != 0:
                        node["phase"] = "patch-failed"
                        raise RuntimeError("Patch run failed")
                    node["phase"] = "patched"
                    checkpoint()
                needs_reboot = _update_health(target, evacuated=node["phase"] != "rebooted")
                result.reboot_required |= needs_reboot
                if needs_reboot:
                    if node["phase"] == "rebooted":
                        raise RuntimeError("Reboot-required marker remains after reboot")
                    node["phase"] = "rebooting"
                    checkpoint()
                    if target.ha_node:
                        _reboot_and_wait(target.config, reboot_timeout, evacuated_ha=True)
                    else:
                        _reboot_and_wait(target.config, reboot_timeout)
                    result.rebooted = True
                    node["phase"] = "rebooted"
                    node["result"] = asdict(result)
                    checkpoint()
                    if target.ha_node:
                        _wait_for_ha(target, drained=True, timeout=120)
                    if _update_health(target, evacuated=False):
                        raise RuntimeError("Reboot-required marker remains after reboot")
                if target.ha_node:
                    _finish_ha(target, node, checkpoint)
                result.status = "updated"
                result.details = "Rebooted, reconnected, and verified" if result.rebooted else "No reboot required"
                if target.ha_node:
                    result.details += ". Native HA scheduling restored"
                node["phase"] = "complete"
                node["result"] = asdict(result)
                checkpoint()
            except (Exception, KeyboardInterrupt) as exc:
                if node["phase"] == "complete":
                    # Verification succeeded. A checkpoint failure must not turn
                    # the completed node into a retryable or inconsistent record.
                    print(f"Could not checkpoint completion of {target.name}: {_failure_message(exc)}")
                else:
                    result.status = "failed"
                    result.details = _failure_message(exc)
                node["result"] = asdict(result)
                for later, skipped in zip(nodes[index + 1:], results[index + 1:]):
                    if later["phase"] != "complete":
                        skipped.status = "skipped"
                        skipped.details = f"Skipped after failure on {target.name}"
                        later["result"] = asdict(skipped)
                store.transition(record.operation_id, "stopped", status="recovery_required", context={"nodes": nodes})
                _print_summary(results)
                print(f"Checkpoint retained: {store.path}; inspect before using --resume.")
                return 1
        write_json_atomic(os.path.join(get_workspace_dir(), "cluster-update-last.json"), {"schema_version": 1, "operation_id": record.operation_id, "nodes": nodes})
        store.complete(record.operation_id)
        _print_summary(results)
        return 0
    finally:
        store.close()


__all__ = ["ClusterUpdateResult", "run_cluster_update"]

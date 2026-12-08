"""Physical capacity admission and target-side recovery for relayed builds."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
import json
import os
import shlex
import subprocess
import time

from lib.build_inputs import BuildInputStore
from lib.build_protocol import MAX_DESCRIPTOR_BYTES
from lib.build_selection import SSHEndpoint
from lib.maintenance_defaults import (
    BASALTWATER_TMP_DIRS, DEFAULT_SETUP_TMPDIR, SETUP_STORAGE_MIN_INODES, SETUP_STORAGE_PEAK_MIB,
    SETUP_STORAGE_RESERVE_MIB, SETUP_STORAGE_TMP_PEAK_MIB, SETUP_STORAGE_TMP_RESERVE_MIB,
)
from lib.progress_utils import format_bytes
from lib.ssh_utils import build_ssh_command, reuse_strict_root_connection, strict_ssh_transport
from lib.validation import validate_filesystem_path
from lib.validators import validate_username


MIB = 1024**2
RESERVE = SETUP_STORAGE_RESERVE_MIB * MIB
INODE_RESERVE = SETUP_STORAGE_MIN_INODES
TEMP_RESERVE = SETUP_STORAGE_TMP_RESERVE_MIB * MIB
SETUP_FREE_MINIMUM = RESERVE + SETUP_STORAGE_PEAK_MIB * MIB


@dataclass
class StorageRequest:
    path: str
    bytes: int = 0
    inodes: int = 0
    # Unnamed allocations may all coexist. Named phases are mutually exclusive.
    phase: tuple[str, int] | None = None
    # A verified tree becomes the replacement by rename on a shared mount.
    reuse_on_mount_of: str | None = None
    # Free capacity checked by setup/deployment guards before temporary work.
    free_floor: int = 0
    inode_floor: int = 0

# Standard-library-only probe works before upgrading the target installation.
# Inputs are passed as a quoted argv document, never interpolated shell code.
PROBE = r'''import json,os,pwd,re,sys
requests=json.loads(sys.argv[1]); rows=[]
with open('/proc/self/mountinfo') as stream:
    mounts=[re.sub(r'\\([0-7]{3})',lambda m:chr(int(m[1],8)),line.split()[4]) for line in stream]
role=sys.argv[2]; roots={}
username=sys.argv[3] if len(sys.argv)>3 else ''
home='/home/'+username
if username:
    try: setup_home=pwd.getpwnam(username).pw_dir
    except KeyError: setup_home=home
if role:
    config='/etc/basaltwater/build-'+role+'/config.json'
    if os.path.lexists(config):
        fd=os.open(config,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        try:
            raw=os.read(fd,8*1024*1024+1)
            if len(raw)>8*1024*1024: raise ValueError('oversized role configuration')
            roots=json.loads(raw)['roots']
            required={'admission','artifacts','releases','verify'} if role=='target' else {'state','inputs','scratch','artifacts','logs'}
            if not isinstance(roots,dict) or set(roots)!=required: raise ValueError('incomplete role roots')
        finally: os.close(fd)
for path in requests:
    logical=path
    if username and path==home: path=setup_home
    prefix='/var/lib/basaltwater/build-'+role+'/'
    if role and path.startswith(prefix): path=roots.get(path[len(prefix):],path)
    if not isinstance(path,str) or not path.startswith('/') or os.path.normpath(path)!=path:
        raise ValueError('invalid role root')
    parent=path
    while not os.path.exists(parent): parent=os.path.dirname(parent)
    parent=os.path.realpath(parent); info=os.stat(parent); usage=os.statvfs(parent)
    mount=max((point for point in mounts if point=='/' or parent==point or parent.startswith(point+'/')),key=len)
    rows.append(dict(path=logical,observed_path=path,mount=mount,device=info.st_dev,
        free_bytes=usage.f_bavail*usage.f_frsize,free_inodes=usage.f_favail,
        inodes_supported=usage.f_files!=0))
print(json.dumps(rows))
'''

# Use the installed maintenance code so recovery can precede the runtime upload
# and work on targets running an earlier controller-compatible release.
TARGET_RECOVERY = r'''from __future__ import annotations

import json
import os
from pathlib import Path
import pwd
import runpy
import stat
import sys


def recover():
    if os.geteuid() != 0 or "SSH_ORIGINAL_COMMAND" in os.environ:
        return os.EX_NOPERM
    root = Path("/opt/basaltwater")
    entrypoint = root / "common/service_tools/build_target.py"
    for path in (*reversed(entrypoint.parents), entrypoint):
        info = path.lstat()
        expected = stat.S_ISREG if path == entrypoint else stat.S_ISDIR
        if not expected(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError("Unsafe installed runtime")
    runpy.run_path(str(entrypoint))["_trusted_libraries"](root)
    sys.path.insert(0, str(root))
    from lib.maintenance_lock import maintenance_lock
    from lib.managed_storage import _cleanup_preflight_pressure, filesystem, storage_lock
    from lib.validators import validate_username

    username, requested = sys.argv[1], json.loads(sys.argv[2])
    names = []
    if username:
        if not validate_username(username):
            raise ValueError("Invalid setup account")
        try:
            names.append(pwd.getpwnam(username).pw_name)
        except KeyError:
            pass  # Setup may not have created this account yet.
    with maintenance_lock(build_slot=False) as acquired:
        if not acquired or os.path.lexists("/var/lib/basaltwater/setup-operation.json"):
            return os.EX_TEMPFAIL
        with storage_lock(cleanup=True):
            failures = []
            for mount, device, size, inodes in requested:
                try:
                    if os.stat(mount).st_dev != device:
                        continue
                except FileNotFoundError:
                    continue
                row = filesystem(mount)
                if (row["mount"] != mount or size > row["total_bytes"]
                        or row["inodes_supported"] and inodes > row["total_inodes"]):
                    continue
                if row["free_bytes"] < size or row["inodes_supported"] and row["free_inodes"] < inodes:
                    failures.append(row | {"required_bytes": size, "required_inodes": inodes})
            if failures:
                _cleanup_preflight_pressure("target delivery", failures, names)
    return os.EX_OK


try:
    result = recover()
except (FileNotFoundError, ImportError, KeyError):
    result = os.EX_UNAVAILABLE
except (OSError, ValueError, RuntimeError):
    result = os.EX_TEMPFAIL
sys.exit(result)
'''


def check_observations(rows: object, requests: list[StorageRequest]) -> list[dict]:
    """Combine concurrent allocations by filesystem, leaving one reserve."""
    paths = list(dict.fromkeys(request.path for request in requests))
    if not isinstance(rows, list) or len(rows) != len(paths):
        raise ValueError("Storage probe returned an incomplete inventory")
    groups = {}
    locations = {}
    for row, path in zip(rows, paths):
        if (not isinstance(row, dict) or row.get("path") != path
                or type(row.get("inodes_supported")) is not bool
                or any(type(row.get(key)) is not int or row[key] < 0
                       for key in ("device", "free_bytes", "free_inodes"))
                or not isinstance(row.get("mount"), str)):
            raise ValueError("Storage probe returned invalid observations")
        validate_filesystem_path(row["mount"])
        if not os.path.isabs(row["mount"]) or os.path.normpath(row["mount"]) != row["mount"]:
            raise ValueError("Storage probe returned an invalid mount path")
        actual = row.get("observed_path", path)
        validate_filesystem_path(actual)
        if not os.path.isabs(actual) or os.path.normpath(actual) != actual:
            raise ValueError("Storage probe returned an invalid physical path")
        locations[path] = row["device"], row["mount"]
        reserve = TEMP_RESERVE if path in BASALTWATER_TMP_DIRS else RESERVE
        group = groups.setdefault(row["device"], dict(
            device=row["device"], mount=row["mount"], mounts=[], paths=[], free_bytes=row["free_bytes"],
            free_inodes=row["free_inodes"], allocations={}, reserve_bytes=reserve, free_floor=0, inode_floor=0,
            inodes_supported=row["inodes_supported"],
        ))
        group["reserve_bytes"] = max(group["reserve_bytes"], reserve)
        if row["mount"] not in group["mounts"]:
            group["mounts"].append(row["mount"])
        if actual not in group["paths"]:
            group["paths"].append(actual)
        group["free_bytes"] = min(group["free_bytes"], row["free_bytes"])
        group["free_inodes"] = min(group["free_inodes"], row["free_inodes"])
    for request in requests:
        device, _mount = locations[request.path]
        group = groups[device]
        group["free_floor"] = max(group["free_floor"], request.free_floor)
        group["inode_floor"] = max(group["inode_floor"], request.inode_floor)
        reuse = request.reuse_on_mount_of
        if reuse is not None and locations[request.path] == locations[reuse]:
            continue
        allocations = group["allocations"]
        budget = allocations.setdefault(request.phase, [0, 0])
        budget[0] += request.bytes
        budget[1] += request.inodes
    result = list(groups.values())
    for group in result:
        allocations = group.pop("allocations")
        retained_bytes, retained_inodes = allocations.pop(None, (0, 0))
        peak_bytes = max((size for size, _ in allocations.values()), default=0)
        peak_inodes = max((count for _, count in allocations.values()), default=0)
        reserve_inodes = 1000 if group["reserve_bytes"] == TEMP_RESERVE else INODE_RESERVE
        group["required_bytes"] = retained_bytes + max(group.pop("free_floor"), group["reserve_bytes"] + peak_bytes)
        group["required_inodes"] = retained_inodes + max(group.pop("inode_floor"), reserve_inodes + peak_inodes)
        group["shortfall_bytes"] = max(0, group["required_bytes"] - group["free_bytes"])
        group["shortfall_inodes"] = (max(0, group["required_inodes"] - group["free_inodes"])
                                      if group["inodes_supported"] else 0)
    return result


def _builder_root(endpoint: SSHEndpoint):
    return nullcontext() if endpoint.enrolled_public_key is None else reuse_strict_root_connection(
        endpoint.host, identity_file=endpoint.identity_file, known_hosts_path=endpoint.known_hosts_file,
        port=endpoint.port, enrolled_public_key=endpoint.enrolled_public_key,
    )


def _read_builder_capacity(endpoint: SSHEndpoint, request_id: str | None = None) -> dict:
    arguments = ["/usr/bin/python3", "-BI", "/opt/basaltwater/common/service_tools/build_host.py", "--inspect-capacity"]
    if request_id is not None:
        arguments.extend(("--request-id", request_id))
    try:
        command = build_ssh_command(endpoint.host, "root", remote_command=shlex.join(arguments))
        for attempt in range(3):
            try:
                raw = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=60, check=True).stdout
                break
            except subprocess.CalledProcessError as error:
                if error.returncode != os.EX_TEMPFAIL or attempt == 2:
                    raise
                time.sleep(1)
        if len(raw) > 64 * 1024:
            raise ValueError("Oversized capacity report")
        report = json.loads(raw)
        if not isinstance(report, dict) or type(report.get("schema")) is not int or report["schema"] != 1:
            raise ValueError("Unsupported capacity report")
        return report
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
        raise ValueError(
            f"Could not inspect logical build admission on {endpoint.host}. "
            "Check that the builder is running current Basaltwater and that its accounting is available."
        ) from None


def require_unadmitted_request(endpoint: SSHEndpoint, request_id: str) -> None:
    """A rejected typed status alone cannot distinguish a missing job from other refusals."""
    with _builder_root(endpoint), strict_ssh_transport(
        endpoint.host, identity_file=endpoint.identity_file, known_hosts_path=endpoint.known_hosts_file,
        port=endpoint.port,
    ):
        request = _read_builder_capacity(endpoint, request_id).get("request")
    if (not isinstance(request, dict) or request.get("request_id") != request_id
            or request.get("input_retained") is not False or request.get("job_retained") is not False):
        raise ValueError("The builder did not confirm that the interrupted submission left no job or input record.")


def _check_builder_capacity(endpoint: SSHEndpoint, report: dict, required_bytes: int, slots: int) -> None:
    try:
        inputs, jobs = report["inputs"], report["jobs"]
        available = inputs["byte_headroom"]
        input_slots, job_slots = inputs["slot_headroom"], jobs["record_headroom"]
        draining = jobs["draining"]
        if (any(type(value) is not int or value < 0 for value in (available, input_slots, job_slots))
                or type(draining) is not bool):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise ValueError(f"Invalid logical build admission report from {endpoint.host}.") from None
    if draining:
        raise ValueError(f"Builder {endpoint.host} is draining and cannot admit new builds.")
    if min(input_slots, job_slots) < slots:
        raise ValueError(f"Builder {endpoint.host} needs {slots} new input and job records, but has "
                         f"{input_slots} input slots and {job_slots} job slots available.")
    if available < required_bytes:
        raise ValueError(
            f"Builder {endpoint.host} needs {format_bytes(required_bytes)} of logical admission headroom "
            f"and has {format_bytes(available)}. Let active builds finish and terminal reservations settle, "
            "then inspect retained charges if headroom stays low."
        )
    print(f"  Builder logical admission: {format_bytes(required_bytes)} needed, {format_bytes(available)} available. "
          f"{slots} requests, {input_slots} input slots and {job_slots} job slots available.")


def _recover_target_storage(endpoint: SSHEndpoint, constrained: list[dict], setup_user: str) -> None:
    limits = [(mount, row["device"], row["required_bytes"], row["required_inodes"])
              for row in constrained for mount in row["mounts"]]
    arguments = ["/usr/bin/timeout", "--kill-after=10s", "600s", "/usr/bin/python3", "-IBu", "-c", TARGET_RECOVERY,
                 setup_user, json.dumps(limits)]
    command = build_ssh_command(endpoint.host, "root", remote_command=shlex.join(arguments))
    print("  Trying one managed cleanup pass on the constrained target filesystems.", flush=True)
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=620, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError("Could not confirm target storage cleanup finished. Check the target before retrying.") from None
    if result.returncode == os.EX_UNAVAILABLE:
        print("  Target cleanup unavailable with the installed runtime. Rechecking capacity.")
    elif result.returncode == os.EX_TEMPFAIL or result.returncode == os.EX_NOPERM:
        print("  Target cleanup deferred because maintenance is busy or unavailable. Rechecking capacity.")
    elif result.returncode != os.EX_OK:
        raise ValueError("Could not confirm target storage cleanup finished. Check the target before retrying.")


def probe(endpoint: SSHEndpoint, requests: list[StorageRequest], *, phase: str, role: str = "",
          setup_user: str = "", builder_admission: tuple[int, int] | None = None,
          recover: bool = False) -> list[dict]:
    if role not in {"", "host", "target"}:
        raise ValueError("Invalid storage role")
    if recover and role != "target":
        raise ValueError("Storage recovery applies only to deployment targets")
    if setup_user and (role != "target" or not validate_username(setup_user)):
        raise ValueError("Invalid target setup account")
    for request in requests:
        validate_filesystem_path(request.path)
        if not os.path.isabs(request.path) or any(type(value) is not int or value < 0 for value in (
                request.bytes, request.inodes, request.free_floor, request.inode_floor)):
            raise ValueError("Invalid storage admission request")
    paths = list(dict.fromkeys(request.path for request in requests))
    arguments = ["python3", "-I", "-B", "-c", PROBE, json.dumps(paths), role]
    if setup_user:
        arguments.append(setup_user)

    def observe() -> list[dict]:
        command = build_ssh_command(endpoint.host, "root", remote_command=shlex.join(arguments))
        response = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=60, check=True)
        if len(response.stdout) > 64 * 1024:
            raise ValueError(f"Storage preflight for {phase} received an oversized response from {endpoint.host}.")
        try:
            observed = check_observations(json.loads(response.stdout), requests)
        except (ValueError, RecursionError):
            raise ValueError(f"Storage preflight for {phase} received invalid data from {endpoint.host}.") from None
        print(f"  Storage preflight {phase}: {json.dumps(observed)}")
        return observed

    # The target is already under the controller's reused root connection.
    builder_root = _builder_root(endpoint) if role == "host" else nullcontext()
    capacity = None
    try:
        with builder_root, strict_ssh_transport(
            endpoint.host, identity_file=endpoint.identity_file,
            known_hosts_path=endpoint.known_hosts_file, port=endpoint.port,
        ):
            rows = observe()
            constrained = [row for row in rows if row["shortfall_bytes"] or row["shortfall_inodes"]]
            if recover and constrained:
                _recover_target_storage(endpoint, constrained, setup_user)
                rows = observe()
            if builder_admission is not None:
                capacity = _read_builder_capacity(endpoint)
    except subprocess.TimeoutExpired:
        raise ValueError(f"Storage preflight for {phase} timed out on {endpoint.host}.") from None
    except (subprocess.CalledProcessError, OSError):
        raise ValueError(
            f"Could not check storage for {phase} on {endpoint.host} over pinned root SSH. "
            "Check root SSH access with the saved identity and verify the installed build storage configuration."
        ) from None
    shortfalls = []
    for row in rows:
        if row["shortfall_bytes"]:
            shortfalls.append(
                f"{row['mount']} needs {format_bytes(row['required_bytes'])} free "
                f"and has {format_bytes(row['free_bytes'])}"
            )
        if row["shortfall_inodes"]:
            shortfalls.append(
                f"{row['mount']} needs {row['required_inodes']:,} free inodes "
                f"and has {row['free_inodes']:,}"
            )
    if shortfalls:
        constrained = [row for row in rows if row["shortfall_bytes"] or row["shortfall_inodes"]]
        mib = 1024**2
        target_mib = max((row["required_bytes"] + mib - 1) // mib for row in constrained)
        min_inodes = max(row["required_inodes"] for row in constrained)
        preview = ["sudo", "python3", "-B", "-m", "lib.managed_storage", "--pressure", "--payloads",
                   "--target-mib", str(target_mib), "--min-free-inodes", str(min_inodes), "--summary"]
        if setup_user:
            preview.extend(("--account", setup_user))
        guidance = (
            "The estimate uses the configured build limits. On the affected host, preview managed cleanup from "
            f"/opt/basaltwater with {shlex.join(preview)}. Check --help on older installations. "
            "Increase filesystem capacity if needed."
        )
        if role == "target":
            guidance += (
                " For generated target policy, review the release sizes and file counts, then rerun "
                "with --build-target-auto --build-limit artifact_bytes BYTES "
                "--build-limit artifact_entries COUNT --dry-run."
            )
        raise ValueError(f"Insufficient storage during {phase}. " + ". ".join(shortfalls) + ". " + guidance)
    if capacity is not None:
        _check_builder_capacity(endpoint, capacity, *builder_admission)
    return rows


def preflight_delivery_storage(config, selected, endpoint, plans) -> dict:
    """Budget all retained bundles plus extraction/copy peaks before bootstrap.

    Existing live releases already consume observed blocks. New staging and
    verification copies are additional allocations. Conservative entry allowances
    include block rounding and directory/inode metadata; these are not quotas.
    """
    target_base = "/var/lib/basaltwater/build-target/"
    bundles = StorageRequest(target_base + "artifacts")
    target = [bundles, StorageRequest(target_base + "releases"), StorageRequest(target_base + "admission")]
    # The target's final system setup and retained-release replay run after
    # delivery has allocated the new bundles and live trees. Budget their
    # guard floors on the same mounts before admitting any work.
    target.extend(StorageRequest(path, free_floor=SETUP_FREE_MINIMUM) for path in (
        "/opt/basaltwater", "/var/cache/apt/archives", "/var/lib/basaltwater", "/var/www", f"/home/{config.username}"))
    inputs, scratch, artifacts, logs, state = [StorageRequest("/var/lib/basaltwater/build-host/" + name)
                                             for name in ("inputs", "scratch", "artifacts", "logs", "state")]
    packaging = 0
    max_entries = 0
    logical_bytes = 0
    for index, plan in enumerate(plans):
        limits = plan.request["limits"]
        size = limits["artifact_bytes"]
        entries = limits["artifact_entries"] + 8
        tree = size + entries * 8192
        # Staging unpacks beside the retained bundle and removes the tree
        # before the next stage. Activation unpacks on the verify filesystem.
        bundles.bytes += size + MAX_DESCRIPTOR_BYTES + 8 * 8192
        bundles.inodes += 8
        target.append(StorageRequest(bundles.path, tree, entries, ("stage", index)))
        root = config.build_target_enrollment["policy"]["applications"][plan.deployment["application"]]["deployment_root"]
        parent = os.path.dirname(root)
        # Count every new live tree without crediting removal of existing
        # releases. Reconciliation prepares one replacement at a time. The
        # separate verification tree needs its own space if a copy is required.
        target.extend((StorageRequest(parent, tree, entries, free_floor=SETUP_FREE_MINIMUM),
                       StorageRequest(parent, tree, entries, ("release", index)),
                       StorageRequest(target_base + "verify", tree, entries, ("release", index),
                                      reuse_on_mount_of=parent, free_floor=SETUP_FREE_MINIMUM)))
        source_size = os.stat(plan.source_path).st_size
        inputs.bytes += source_size
        logical_bytes += BuildInputStore._reservation(source_size, plan.request)
        inputs.inodes += 16
        artifacts.bytes += size + MAX_DESCRIPTOR_BYTES
        logs.bytes += limits["log_bytes"]
        scratch.bytes = max(scratch.bytes, limits["scratch_bytes"])
        packaging = max(packaging, tree + size + MAX_DESCRIPTOR_BYTES)
        max_entries = max(max_entries, limits["artifact_entries"])
    scratch.inodes = max_entries + 16
    # Export snapshot and bundle temporary trees live beside final artifacts.
    artifacts.bytes += packaging
    artifacts.inodes = max_entries + 16
    # Artifact extraction and isolated builds use their own private roots.
    temporary = StorageRequest(DEFAULT_SETUP_TMPDIR, SETUP_STORAGE_TMP_PEAK_MIB * MIB, 1000)
    target.append(StorageRequest(temporary.path, temporary.bytes, temporary.inodes, inode_floor=INODE_RESERVE))
    builder = [inputs, scratch, artifacts, logs, state, temporary]
    return {"target": probe(endpoint, target, phase="target delivery", role="target", setup_user=config.username,
                            recover=not config.dry_run),
            "builder": probe(selected.endpoint, builder, phase="builder admission", role="host",
                             builder_admission=(logical_bytes, len(plans)))}

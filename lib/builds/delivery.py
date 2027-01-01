"""Bounded internal controller composition of prepared builds and deployments."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
import hashlib
import math
import os
import shutil
import stat
import tempfile
import time
from typing import Any

from lib.builds.artifacts import readdress_artifact, unpack_artifact
from lib.builds.client import (
    BuildClientError,
    BuildHostClient,
    BuildHostConnectionError,
    BuildHostProtocolError,
    BuildHostRemoteError,
    BuildHostTransportError,
    BuildSubmissionUnconfirmed,
    _absolute_path,
    _open_private_directory,
    _open_trusted_file,
    _validate_job_record,
)
from lib.builds.manifest import DEBIAN_PLATFORM
from lib.builds.protocol import MAX_DESCRIPTOR_BYTES, encode_document, request_digest
from lib.builds.reuse import BuildCache, FinishedBuild, site_name
from lib.builds.source import MAX_SNAPSHOT_BYTES
from lib.builds.target_client import (
    BuildTargetClient, TargetConnectionError, TargetOperationUnconfirmed, TargetProtocolError,
    TargetRemoteError, TargetTransportError, _acknowledgement, _admission,
)
from lib.builds.target_service import MAX_HEADER_LINE_BYTES, RELEASE_REJECTED, _parse_header, target_error_codes
from lib.builds.values import REUSE_KEY_PATTERN, file_identity
from lib.operation_state import OperationRecord, OperationStateError, OperationStateStore


MAX_PLANS = 16
MAX_CONTEXT_BYTES = 64 * 1024
MAX_DELIVERY_SECONDS = 24 * 3600
MIN_WORKSPACE_HEADROOM_BYTES = 256 * 1024**2
PROGRESS_INTERVAL = 15
_STAGE_STORAGE_ERRORS = {"artifact_byte_limit", "artifact_record_limit", "storage_exhausted"}
_DELIVERABLE_BUILD_STATES = {"queued", "running", "succeeded"}
_ARTIFACT_RETRY_PHASES = {"downloading", "verifying", "staging"}
TAGS_CHANGED = ('This commit was built before its Git tags changed, so it will be built again. If the build '
                'does not read tags, set "build_reuse": "ignore-tags" in basaltwater.json')


@dataclass(frozen=True)
class DeliveryPlan:
    """Caller-retained pinned inputs; keys and request IDs are never generated."""

    request: Mapping[str, Any]
    source_path: str | os.PathLike[str]
    deployment: Mapping[str, Any]
    idempotency_key: str
    required_tools: tuple[str, ...]
    ttl_seconds: int = 3600
    # Plans with equal keys can share one finished build. None always builds.
    reuse_key: str | None = None


@dataclass(frozen=True)
class ApplicationDeliveryReceipt:
    """Evidence of one acknowledged activation, without deployment authority."""

    application: str
    request_id: str
    operation_id: str
    generation: int
    artifact_sha256: str
    artifact_size: int
    status: str = "completed"
    # The request that made this bundle, when an earlier build was reused.
    reused_from: str | None = None


@dataclass(frozen=True)
class DeliveryReceipt:
    """Ordered completed activations and their private durable evidence file."""

    applications: tuple[ApplicationDeliveryReceipt, ...]
    receipt_path: str


@dataclass(frozen=True)
class BuildFailure:
    """An unsuccessful outcome from a validated builder receipt."""

    application: str
    request_id: str
    state: str
    reason: str

    def __str__(self) -> str:
        return f"Builder reported {self.state} ({self.reason}) for {self.application} (request {self.request_id})."


class DeliveryStepError(RuntimeError):
    """A typed endpoint failure with only fixed codes and validated identities."""

    def __init__(self, endpoint: str, method: str, plan: DeliveryPlan | None, error: BuildClientError) -> None:
        code = None
        if isinstance(error, (BuildSubmissionUnconfirmed, TargetOperationUnconfirmed)):
            code = error.error_code
            outcome = "outcome unconfirmed"
        elif isinstance(error, (BuildHostRemoteError, TargetRemoteError)):
            code = error.code
            outcome = "service refused the operation"
        elif isinstance(error, (BuildHostProtocolError, TargetProtocolError)):
            outcome = "invalid or incomplete reply"
        elif isinstance(error, (BuildHostTransportError, TargetTransportError)):
            outcome = "SSH transport failed"
        else:
            outcome = "client operation failed"
        target_stage = endpoint == "Target" and method == "stage"
        codes = target_error_codes(method if endpoint == "Target" else "")
        if code == RELEASE_REJECTED and method == "activate":
            outcome = "the new release failed its checks and the target rolled it back"
        elif code in codes:
            outcome += f", service code {code}"
        identity = f" for {plan.deployment['application']} (request {plan.request['request_id']})" if plan else ""
        self.target_stage_failure = None
        self.service_code = code
        if target_stage:
            if isinstance(error, TargetOperationUnconfirmed) and error.operation_id is not None:
                identity += f" (target operation {error.operation_id})"
            self.target_stage_failure = f"target_stage_{code if code in codes else 'unconfirmed'}"
        super().__init__(f"{endpoint} {method}{identity} stopped ({outcome}).")


class DeliveryRecoveryRequired(RuntimeError):
    """Inspect durable identities before any explicit recovery or new work."""

    def __init__(self, journal_path: str, *, build_failure: BuildFailure | None = None,
                 build_retryable: bool = False, staging_retryable: bool = False) -> None:
        self.journal_path = journal_path
        self.build_failure = build_failure
        self.build_retryable = build_retryable
        self.staging_retryable = staging_retryable
        detail = ""
        if build_failure is not None:
            guidance = ("Inspect the managed worker on the builder." if build_failure.state == "expired"
                        else "Inspect this request's log on the builder.")
            detail = f"{build_failure} {guidance} "
        super().__init__(
            f"{detail}Delivery stopped; preserve {journal_path} and all workspace files. "
            "Inspect builder.status(request_id) and target.status(operation_id) using "
            "the recorded IDs. For a lost reserve reply, explicitly recover with "
            "target.reserve using the SAME recorded idempotency key and exact "
            "caller-retained inputs. Reconcile staged bytes and actual activation "
            "state before any replay; never generate replacement IDs or cancel "
            "automatically. Completed application receipts remain evidence."
        )


class StagingRecoveryConflict(ValueError):
    """Live target evidence conflicts with the original staging checkpoint."""


def _positive(value: object, maximum: float, label: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= maximum:
        raise ValueError(f"{label} must be finite, positive and at most {maximum}")
    return float(value)


def _hash_private(path: str, maximum: int, tick: Callable[[], None]) -> tuple[str, int]:
    parent = _open_private_directory(os.path.dirname(path))
    os.close(parent)
    descriptor, identity = _open_trusted_file(path, "Delivery input", private=True)
    try:
        size = os.fstat(descriptor).st_size
        if not 1 <= size <= maximum:
            raise ValueError("Delivery input exceeds its byte bound")
        digest = hashlib.sha256()
        remaining = size
        while remaining:
            tick()
            chunk = os.read(descriptor, min(64 * 1024, remaining))
            if not chunk:
                raise ValueError("Delivery input was truncated")
            digest.update(chunk)
            remaining -= len(chunk)
        if (os.read(descriptor, 1) or file_identity(os.fstat(descriptor)) != identity
                or file_identity(os.stat(path, follow_symlinks=False)) != identity):
            raise ValueError("Delivery input changed")
        return digest.hexdigest(), size
    finally:
        os.close(descriptor)


def _validated(plan: DeliveryPlan, tick: Callable[[], None]) -> DeliveryPlan:
    if (not isinstance(plan, DeliveryPlan) or not isinstance(plan.request, Mapping)
            or not isinstance(plan.deployment, Mapping)):
        raise ValueError("Expected a DeliveryPlan")
    # The same pure parser bounds the actual reservation wire document and
    # checks the full request/projection binding, explicit key and TTL.
    _, fields = _parse_header(encode_document({
        "schema": 1, "action": "reserve", "application": plan.deployment.get("application"),
        "idempotency_key": plan.idempotency_key, "request": plan.request,
        "deployment": plan.deployment, "ttl_seconds": plan.ttl_seconds,
    }, maximum=MAX_HEADER_LINE_BYTES - 1) + b"\n")
    request, deployment = fields["request"], fields["deployment"]
    if request["platform"] != DEBIAN_PLATFORM:
        raise ValueError("Delivery supports only Debian 13 x86_64")
    tools = plan.required_tools
    if (not isinstance(tools, tuple) or len(tools) > 3
            or any(not isinstance(tool, str) or tool not in {"go", "node", "python"} for tool in tools)
            or len(set(tools)) != len(tools)):
        raise ValueError("Required tools must be distinct explicit supported tool names")
    if plan.reuse_key is not None and (not isinstance(plan.reuse_key, str)
                                       or REUSE_KEY_PATTERN.fullmatch(plan.reuse_key) is None):
        raise ValueError("Invalid build reuse key")
    # Ensure later stage headers fit too, before any target reservation.
    _parse_header(encode_document({
        "schema": 1, "action": "stage", "operation_id": "0" * 32,
        "generation": 4096, "request": request, "deployment": deployment,
        "artifact_sha256": "0" * 64,
        "artifact_size": request["limits"]["artifact_bytes"] + MAX_DESCRIPTOR_BYTES + 1024,
    }, maximum=MAX_HEADER_LINE_BYTES - 1) + b"\n")
    source_path = _absolute_path(plan.source_path, "Source snapshot")
    digest, _ = _hash_private(source_path, MAX_SNAPSHOT_BYTES, tick)
    if digest != request["source"]["snapshot_sha256"]:
        raise ValueError("Pinned snapshot does not match the request")
    return DeliveryPlan(request, source_path, deployment, plan.idempotency_key, tools, plan.ttl_seconds,
                        plan.reuse_key)


def _check_workspace_capacity(root: int, plans: Sequence[DeliveryPlan]) -> None:
    """Budget all retained bundles/trees on the already validated filesystem.

    This is admission headroom, not a filesystem reservation. Concurrent disk
    consumers and filesystem-specific quotas can still cause later I/O errors.
    """
    capacity = os.fstatvfs(root)
    if capacity.f_frsize <= 0 or capacity.f_bsize <= 0 or capacity.f_bavail < 0:
        raise ValueError("Delivery workspace capacity is unavailable")
    allocation = max(4096, capacity.f_frsize, capacity.f_bsize)
    # Four maximum-sized state documents plus allocation for locks, receipts
    # and atomic-write temporaries. Bundle/tree publication renames, not copies.
    retained = 4 * 1024**2 + 8 * allocation
    for plan in plans:
        limits = plan.request["limits"]
        retained += (
            2 * limits["artifact_bytes"] + MAX_DESCRIPTOR_BYTES + 1024
            # Every inventoried file/directory can need an allocation unit plus
            # inode/directory metadata. Include the bundle and extraction root.
            + (limits["artifact_entries"] + 2) * (allocation + 4096)
        )
    headroom = max(MIN_WORKSPACE_HEADROOM_BYTES, (retained + 9) // 10)
    required = retained + headroom
    available = capacity.f_bavail * capacity.f_frsize
    required_inodes = 10000 + sum(plan.request["limits"]["artifact_entries"] + 8 for plan in plans)
    available_inodes = capacity.f_favail
    if available < required or capacity.f_files and available_inodes < required_inodes:
        raise ValueError(
            f"Insufficient delivery workspace capacity: need {required} available bytes "
            f"and {required_inodes} inodes including headroom, have {available} bytes "
            f"and {available_inodes} inodes; lower request ceilings or provision more space"
        )


class BuildDeliveryController:
    """Compose exclusively borrowed trusted clients for bounded delivery.

    Calls temporarily lower the existing transport timeout to the remaining
    overall budget. Clients must not be shared concurrently during delivery.
    """

    def __init__(self, *, builder: BuildHostClient, target: BuildTargetClient,
                 workspace: str | os.PathLike[str], timeout_seconds: float = 3600,
                 poll_interval: float = 1, clock: Callable[[], float] = time.monotonic,
                 sleeper: Callable[[float], None] = time.sleep,
                 progress: Callable[[str], None] | None = None,
                 observe_queue: Callable[[float], tuple[str, bool]] | None = None,
                 recover_stage: Callable[[DeliveryPlan, int], None] | None = None,
                 renew_stage: Callable[[list[dict[str, Any]]], None] | None = None,
                 cache: BuildCache | None = None) -> None:
        self.builder = builder
        self.target = target
        self.workspace = _absolute_path(workspace, "Delivery workspace")
        self.timeout_seconds = _positive(timeout_seconds, MAX_DELIVERY_SECONDS, "Delivery timeout")
        self.poll_interval = _positive(poll_interval, 60, "Poll interval")
        self.clock, self.sleeper = clock, sleeper
        self.progress = progress
        self.observe_queue = observe_queue
        self.recover_stage = recover_stage
        self.renew_stage = renew_stage
        self.cache = cache
        self.journal_path = os.path.join(self.workspace, "delivery.json")

    def deliver(self, plans: Sequence[DeliveryPlan], *, resume: OperationRecord | None = None) -> DeliveryReceipt:
        """Reserve all, build/verify/stage all, then activate sequentially.

        Any failure after intent persistence keeps the unfinished guard.
        The setup caller can resume a validated build or stage checkpoint.
        """
        deadline = self.clock() + self.timeout_seconds
        active_plan = None

        def report(message: str) -> None:
            if self.progress is not None:
                self.progress(message)

        def remaining() -> float:
            value = deadline - self.clock()
            if not math.isfinite(value) or value <= 0:
                raise TimeoutError("Delivery deadline reached; remote work may still be running")
            return value

        def tick() -> None:
            remaining()

        def invoke(client: BuildHostClient | BuildTargetClient, method: str,
                   *args: Any, **kwargs: Any) -> Any:
            # Both concrete clients use this finite per-call transport bound.
            target_call = client is self.target
            transport = client._transport if isinstance(client, BuildTargetClient) else client
            original = transport.timeout
            transport.timeout = min(original, remaining())
            try:
                return getattr(client, method)(*args, **kwargs)
            except (BuildHostConnectionError, TargetConnectionError):
                raise
            except BuildClientError as error:
                raise DeliveryStepError("Target" if target_call else "Builder", method, active_plan, error) from None
            finally:
                transport.timeout = original

        root = _open_private_directory(self.workspace)
        try:
            self._check_state_files()
            with OperationStateStore(self.journal_path).ownership() as store:
                operation = store.load()
                if operation != resume:
                    raise DeliveryRecoveryRequired(self.journal_path)
                # A workspace belongs to exactly one delivery. Bounded retained
                # evidence is never pruned, reused or overwritten by a new run.
                if resume is None:
                    with os.scandir(root) as entries:
                        if any(item.name != "delivery.json.lock" for item in entries):
                            raise FileExistsError("Delivery workspace contains retained evidence; preserve it")
                if (not isinstance(plans, Sequence) or isinstance(plans, (str, bytes))
                        or not 1 <= len(plans) <= MAX_PLANS):
                    raise ValueError(f"Delivery requires 1 to {MAX_PLANS} plans")
                selected = [_validated(plan, tick) for plan in plans]
                for values in (
                    [plan.deployment["application"] for plan in selected],
                    [plan.request["request_id"] for plan in selected],
                    [plan.idempotency_key for plan in selected],
                ):
                    if len(set(values)) != len(values):
                        raise ValueError("Applications, request IDs and keys must each be unique")
                capacity_plans = selected if resume is None else [
                    plan for plan, entry in zip(selected, resume.context["applications"], strict=True)
                    if entry["status"] in {"reserved", "building", "downloading", "verifying"}
                ]
                _check_workspace_capacity(root, capacity_plans)
                receipt_name = "receipt-" + selected[0].idempotency_key + ".json"
                # Every plan is fully locally validated before the first probe;
                # every grant/tool check finishes before the first mutation.
                report(f"Checking builder and target access for {len(selected)} application(s)")
                capabilities = invoke(self.builder, "capabilities")
                for plan in selected:
                    active_plan = plan
                    self._preflight(plan, capabilities,
                                    invoke(self.target, "preflight", plan.deployment["application"]))
                context: dict[str, Any] = {"schema": 1, "applications": [
                    {"application": plan.deployment["application"],
                     "project": plan.request["project"], "request_id": plan.request["request_id"],
                     "idempotency_key": plan.idempotency_key,
                     "request_sha256": request_digest(plan.request),
                     "source": dict(plan.request["source"]),
                     "deployment_sha256": hashlib.sha256(encode_document(plan.deployment)).hexdigest(),
                     "status": "prepared"}
                    for plan in selected
                ]}
                encode_document(context, maximum=MAX_CONTEXT_BYTES)
                if resume is None:
                    operation = store.begin("build_delivery", "controller-workspace", "prepared", context=context)
                else:
                    entries = resume.context["applications"]
                    statuses = [entry["status"] for entry in entries]
                    staged = statuses.count("staged")
                    active = statuses[staged:staged + 1]
                    checkpoint = active if active and active[0] in _ARTIFACT_RETRY_PHASES | {"building"} else []
                    retained = ["staged"] * staged + checkpoint
                    if (resume.phase not in _ARTIFACT_RETRY_PHASES | {"reserved", "building", "staged", "recovery_required"}
                            or statuses != retained + ["reserved"] * (len(entries) - len(retained))
                            or (checkpoint == ["building"]
                                and entries[staged].get("build_state") not in _DELIVERABLE_BUILD_STATES)
                            or (checkpoint and checkpoint[0] in _ARTIFACT_RETRY_PHASES
                                and entries[staged].get("build_state") != "succeeded")
                            or any(any(saved.get(key) != value for key, value in prepared.items() if key != "status")
                                   for saved, prepared in zip(entries, context["applications"], strict=True))):
                        raise DeliveryRecoveryRequired(self.journal_path)
                    context = {"schema": 1, "applications": [dict(entry) for entry in entries]}
                    if checkpoint == ["staging"]:
                        plan, entry = selected[staged], entries[staged]
                        path = os.path.join(self.workspace, "artifact-" + entry["request_id"] + ".bundle")
                        digest, size = _hash_private(path, plan.request["limits"]["artifact_bytes"]
                                                     + MAX_DESCRIPTOR_BYTES + 1024, tick)
                        if (digest, size) != (entry["artifact_sha256"], entry["artifact_size"]):
                            raise ValueError("Retained staged artifact identity differs")

                def save(entry: dict[str, Any], phase: str) -> None:
                    entry["status"] = phase
                    encode_document(context, maximum=MAX_CONTEXT_BYTES)
                    store.transition(operation.operation_id, phase, context=context)

                def stage(plan: DeliveryPlan, entry: dict[str, Any], path: str, *, resuming: bool = False) -> None:
                    size = entry["artifact_size"]
                    arguments = self._mutation(plan, entry) | {"artifact_path": path, "artifact_size": size}
                    try:
                        acknowledgement = invoke(self.target, "stage", **arguments)
                    except DeliveryStepError as error:
                        if self.recover_stage is None or not (
                                error.service_code in _STAGE_STORAGE_ERRORS
                                or resuming and error.service_code == "rejected"):
                            raise
                        self._current(plan, entry, invoke(self.target, "status", entry["operation_id"]))
                        report(f"{entry['application']} · Checking target storage before retrying the same artifact")
                        try:
                            self.recover_stage(plan, size)
                        except (OSError, ValueError):
                            raise error from None
                        acknowledgement = invoke(self.target, "stage", **arguments)
                    entry["stage_receipt"] = _acknowledgement(
                        acknowledgement, "stage", self._mutation(plan, entry) | {"artifact_size": size},
                    )
                    save(entry, "staged")

                build_failure = None
                try:
                    applications = context["applications"]
                    if resume is None:
                        report("Reserving target deployments")
                        for plan, entry in zip(selected, applications, strict=True):
                            active_plan = plan
                            save(entry, "reserving")
                            admission = invoke(self.target, "reserve", **self._reservation(plan))
                            # Save the returned recovery IDs before any further call.
                            entry.update(operation_id=admission["operation_id"], generation=admission["generation"],
                                         bindings_sha256=admission["bindings_sha256"])
                            save(entry, "reserved")
                            self._current(plan, entry, admission)
                    else:
                        report("Checking original target reservations")
                        expired = False
                        for plan, entry in zip(selected, applications, strict=True):
                            active_plan = plan
                            admission = invoke(self.target, "status", entry["operation_id"])
                            try:
                                self._current(plan, entry, admission, allow_expired=self.renew_stage is not None)
                            except ValueError:
                                raise StagingRecoveryConflict(
                                    "The target did not confirm that every original reservation is still desired "
                                    "and unactivated."
                                ) from None
                            expired |= admission["expired"]
                        if expired and self.renew_stage is not None:
                            report("Renewing the original unactivated target reservations")
                            intents = [{key: entry[key] for key in (
                                "operation_id", "generation", "application", "project", "request_id",
                                "request_sha256", "source", "bindings_sha256", "idempotency_key",
                            )} | {"ttl_seconds": plan.ttl_seconds}
                                       for plan, entry in zip(selected, applications, strict=True)]
                            tick()
                            self.renew_stage(intents)
                            for plan, entry in zip(selected, applications, strict=True):
                                active_plan = plan
                                self._current(plan, entry, invoke(self.target, "status", entry["operation_id"]))
                    for index, (plan, entry) in enumerate(zip(selected, context["applications"]), start=1):
                        active_plan = plan
                        label = f"[{index}/{len(selected)}] {entry['application']} ({entry['request_id']})"
                        path = os.path.join(self.workspace, "artifact-" + entry["request_id"] + ".bundle")
                        if resume is not None and entry["status"] in {"staged", "staging"}:
                            if entry["status"] == "staged":
                                continue
                            report(f"{label} · Resuming the original artifact stage")
                            stage(plan, entry, path, resuming=True)
                            continue
                        if entry["status"] == "reserved":
                            if resume is not None:
                                # Only an interrupted copy of a finished build can be here.
                                self._discard_copy(path, entry["request_id"])
                            earlier = zip(selected[:index - 1], context["applications"][:index - 1], strict=True)
                            copied = self._copy_finished_build(
                                plan, path, label, earlier, capabilities["tool_versions"], report,
                            )
                            tick()
                            if copied is not None:
                                entry.update(build_state="succeeded", **copied)
                                save(entry, "staging")
                                report(f"{label} · Staging artifact on target")
                                stage(plan, entry, path)
                                continue
                        resuming_artifact = entry["status"] in {"downloading", "verifying"}
                        resuming_build = entry["status"] == "building" or resuming_artifact
                        if resuming_build:
                            report(f"{label} · Checking the original builder request")
                        else:
                            save(entry, "submitting")
                            report(f"{label} · Submitting build and pinned source")
                        submitted_at = self.clock()
                        elapsed_label = "resuming the build" if resuming_build else "submission started"
                        last_update = submitted_at
                        last_state = ""
                        queue_status = "Queued for the builder worker"
                        next_queue_observation = submitted_at + PROGRESS_INTERVAL
                        if resuming_build:
                            job = invoke(self.builder, "status", entry["request_id"])
                        else:
                            job = invoke(self.builder, "submit", plan.request, plan.source_path)
                        while True:
                            job = _validate_job_record(job, entry["request_id"], dict(plan.request))
                            if resuming_artifact and (job["state"] != "succeeded" or job["cancel_requested"]):
                                raise StagingRecoveryConflict("The original builder request no longer has a deliverable artifact")
                            if entry.get("build_state") != job["state"]:
                                entry["build_state"] = job["state"]
                                save(entry, "building")
                            if job["state"] not in _DELIVERABLE_BUILD_STATES or job["cancel_requested"]:
                                build_failure = BuildFailure(
                                    entry["application"], entry["request_id"], job["state"],
                                    job["reason"] or "cancellation_requested",
                                )
                                report(f"{label} · Builder reported {build_failure.reason.replace('_', ' ')}")
                                raise RuntimeError("Builder reported an unsuccessful build")
                            observed = self.clock()
                            worker_blocked = False
                            if job["state"] == "queued" and self.observe_queue and observed >= next_queue_observation:
                                queue_status, worker_blocked = self.observe_queue(remaining())
                                observed = self.clock()
                                next_queue_observation = observed + 4 * PROGRESS_INTERVAL
                                if worker_blocked:
                                    job = invoke(self.builder, "status", entry["request_id"])
                                    if job["state"] != "queued":
                                        continue
                            if worker_blocked or job["state"] != last_state or observed - last_update >= PROGRESS_INTERVAL:
                                last_state, last_update = job["state"], observed
                                status = {"queued": queue_status, "running": "Building",
                                          "succeeded": "Build succeeded"}[last_state]
                                report(f"{label} · {status} ({int(observed - submitted_at)}s since {elapsed_label})")
                            if worker_blocked:
                                raise RuntimeError("Builder worker requires attention before the queued build can continue")
                            tick()
                            if job["state"] == "succeeded":
                                break
                            self.sleeper(min(self.poll_interval, remaining()))
                            job = invoke(self.builder, "status", entry["request_id"])
                        artifact = job["artifact"]
                        if artifact["request_sha256"] != entry["request_sha256"]:
                            raise ValueError("Artifact belongs to different build inputs")
                        if resuming_artifact and (entry["artifact_sha256"], entry["artifact_size"]) != (
                            artifact["sha256"], artifact["size"],
                        ):
                            raise StagingRecoveryConflict("The builder artifact differs from the original download checkpoint")
                        entry.update(artifact_sha256=artifact["sha256"], artifact_size=artifact["size"])
                        if not resuming_artifact or not os.path.lexists(path):
                            save(entry, "downloading")
                            report(f"{label} · Downloading artifact ({artifact['size'] / 1024**2:.1f} MiB)")
                            invoke(self.builder, "download_artifact", entry["request_id"], path,
                                   artifact["sha256"], artifact["size"])
                        tick()
                        digest, size = _hash_private(path, plan.request["limits"]["artifact_bytes"]
                                                     + MAX_DESCRIPTOR_BYTES + 1024, tick)
                        if (digest, size) != (artifact["sha256"], artifact["size"]):
                            raise ValueError("Downloaded artifact identity differs")
                        save(entry, "verifying")
                        report(f"{label} · Verifying and unpacking artifact")
                        verified = os.path.join(self.workspace, "verified-" + entry["request_id"])
                        fresh_directory = (tempfile.TemporaryDirectory(prefix=".verify-retry-", dir=self.workspace)
                                           if resuming_artifact and os.path.lexists(verified) else nullcontext())
                        with fresh_directory as temporary:
                            # A previous unpack may have published before returning. Preserve it as
                            # evidence and verify the original bundle into a fresh tree.
                            destination = os.path.join(temporary, "verified") if temporary else verified
                            descriptor = unpack_artifact(path, plan.request, destination,
                                                         expected_sha256=artifact["sha256"])
                        descriptor_digest = hashlib.sha256(
                            encode_document(descriptor, maximum=MAX_DESCRIPTOR_BYTES),
                        ).hexdigest()
                        if descriptor_digest != artifact["descriptor_sha256"]:
                            raise ValueError("Downloaded descriptor identity differs")
                        save(entry, "staging")
                        report(f"{label} · Staging artifact on target")
                        stage(plan, entry, path)
                    # Refresh ALL admissions after the last stage and immediately
                    # before the activation loop. The target still checks under lock.
                    report("Checking staged deployments before activation")
                    for plan, entry in zip(selected, context["applications"]):
                        active_plan = plan
                        admission = invoke(self.target, "status", entry["operation_id"])
                        self._current(plan, entry, admission)
                    for plan, entry in zip(selected, context["applications"]):
                        active_plan = plan
                        save(entry, "activating")
                        report(f"{entry['application']} · Activating staged deployment")
                        try:
                            acknowledgement = invoke(self.target, "activate", **self._mutation(plan, entry))
                        except DeliveryStepError as error:
                            if error.service_code == RELEASE_REJECTED:
                                entry["rejected"] = True
                            raise
                        entry["activation_receipt"] = _acknowledgement(
                            acknowledgement, "activate", self._mutation(plan, entry),
                        )
                        save(entry, "completed")
                    tick()
                    # Exclusive receipt publication preserves every successful
                    # delivery, independently of the store's rotating last result.
                    payload = encode_document(context, maximum=MAX_CONTEXT_BYTES)
                    descriptor_fd = os.open(receipt_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                            0o600, dir_fd=root)
                    with os.fdopen(descriptor_fd, "wb") as stream:
                        stream.write(payload)
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.fsync(root)
                    store.complete(operation.operation_id)
                    return DeliveryReceipt(tuple(ApplicationDeliveryReceipt(**{
                        key: entry[key] for key in (
                            "application", "request_id", "operation_id", "generation",
                            "artifact_sha256", "artifact_size",
                        )
                    }, reused_from=entry.get("reused_from")) for entry in context["applications"]), os.path.join(self.workspace, receipt_name))
                except (Exception, KeyboardInterrupt) as error:
                    # Never mask uncertainty with a second remote mutation. If
                    # even this update fails, the preceding durable phase guards it.
                    try:
                        store.transition(operation.operation_id, "recovery_required",
                                         status="recovery_required", context=context)
                    except (Exception, KeyboardInterrupt):
                        pass
                    cause = error if isinstance(error, (
                        BuildHostConnectionError, TargetConnectionError, DeliveryStepError, StagingRecoveryConflict,
                    )) else None
                    statuses = {entry["status"] for entry in context["applications"]}
                    build_retryable = "building" in statuses and statuses <= {"reserved", "staged", "building"}
                    staging_retryable = statuses <= _ARTIFACT_RETRY_PHASES | {"reserved", "staged"}
                    raise DeliveryRecoveryRequired(self.journal_path, build_failure=build_failure,
                                                   build_retryable=build_retryable,
                                                   staging_retryable=staging_retryable) from cause
        finally:
            os.close(root)

    def _copy_finished_build(self, plan: DeliveryPlan, path: str, label: str,
                             earlier: Iterable[tuple[DeliveryPlan, dict[str, Any]]],
                             versions: Mapping[str, str],
                             report: Callable[[str], None]) -> dict[str, Any] | None:
        """Verify an equivalent build under this request's identity, or return None to build."""
        if plan.reuse_key is None:
            return None
        build = next((FinishedBuild(
            os.path.join(self.workspace, "artifact-" + entry["request_id"] + ".bundle"),
            entry["artifact_sha256"], entry["artifact_size"],
            entry.get("reused_from", entry["request_id"]), site_name(other.deployment),
        ) for other, entry in earlier if other.reuse_key == plan.reuse_key), None)
        cached = build is None and self.cache is not None
        if cached:
            build = self.cache.find(plan.reuse_key)
            if build is None and self.cache.differs_only_in_tags(plan.reuse_key):
                report(f"{label} · {TAGS_CHANGED}")
        if build is None:
            return None
        request_id = plan.request["request_id"]
        report(f"{label} · Reusing the build from {build.describe()}")
        try:
            copy = readdress_artifact(build.path, plan.request, path, expected_sha256=build.sha256)
            # Planning, worker execution and a later retry can observe different versions.
            if copy["descriptor"]["toolchains"] != {name: versions[name] for name in plan.required_tools}:
                raise ValueError("Builder tool versions changed")
            unpack_artifact(path, plan.request, os.path.join(self.workspace, "verified-" + request_id),
                            expected_sha256=copy["sha256"])
        except (OSError, ValueError):
            report(f"{label} · That build could not be verified, so a new one is needed")
            self._discard_copy(path, request_id)
            if cached:
                try:
                    self.cache.discard(plan.reuse_key, expected=build)
                except (OSError, ValueError):
                    report(f"{label} · Could not remove the unusable cached build")
            return None
        return {"artifact_sha256": copy["sha256"], "artifact_size": copy["size"], "reused_from": build.request_id}

    def _discard_copy(self, path: str, request_id: str) -> None:
        """Remove a copy made before its request was submitted or staged anywhere."""
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        verified = os.path.join(self.workspace, "verified-" + request_id)
        if os.path.lexists(verified):
            shutil.rmtree(verified)

    def _check_state_files(self) -> None:
        for suffix in ("", ".lock", ".last.json"):
            path = self.journal_path + suffix
            if os.path.lexists(path):
                descriptor, _ = _open_trusted_file(path, "Delivery state", private=True)
                try:
                    info = os.fstat(descriptor)
                    if stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > 1024 * 1024:
                        raise OperationStateError("Unsafe or oversized delivery state")
                finally:
                    os.close(descriptor)

    @staticmethod
    def _reservation(plan: DeliveryPlan) -> dict[str, Any]:
        return {"idempotency_key": plan.idempotency_key, "application": plan.deployment["application"],
                "request": plan.request, "deployment": plan.deployment, "ttl_seconds": plan.ttl_seconds}

    @staticmethod
    def _mutation(plan: DeliveryPlan, entry: dict[str, Any]) -> dict[str, Any]:
        return {"operation_id": entry["operation_id"], "generation": entry["generation"],
                "request": plan.request, "deployment": plan.deployment,
                "artifact_sha256": entry["artifact_sha256"]}

    @staticmethod
    def _preflight(plan: DeliveryPlan, capabilities: dict[str, Any], grant: dict[str, Any]) -> None:
        request, deployment = plan.request, plan.deployment
        builder = capabilities["projects"].get(request["project"], capabilities["projects"].get("*"))
        routes = [{key: item[key] for key in ("name", "type", "domain", "path")}
                  for item in deployment["components"]]
        if (grant["application"] != deployment["application"] or grant["project"] != request["project"]
                or grant["platform"] != request["platform"]
                or sorted(grant["routes"], key=lambda item: item["name"]) != routes
                or any(request["limits"][key] > grant["limits"][key] for key in grant["limits"])):
            raise ValueError("Target preflight does not grant this delivery")
        if (builder is None or builder["platform"] != request["platform"]
                or any(request["limits"][key] > builder["limits"][key] for key in request["limits"])
                or any(tool not in builder["runtimes"] or not capabilities["tool_versions"].get(tool)
                       for tool in plan.required_tools)):
            raise ValueError("Builder preflight lacks the requested project, platform, limits or tools")

    @staticmethod
    def _current(plan: DeliveryPlan, entry: dict[str, Any], record: dict[str, Any], *,
                 allow_expired: bool = False) -> None:
        checked = _admission(record, "reserve", BuildDeliveryController._reservation(plan))
        if (checked["operation_id"] != entry["operation_id"] or checked["generation"] != entry["generation"]
                or checked["bindings_sha256"] != entry["bindings_sha256"]
                or checked["state"] != "reserved" or checked["superseded"]
                or checked["effective_status"] != ("expired" if allow_expired and checked["expired"] else "reserved")
                or checked["expired"] and not allow_expired):
            raise ValueError("Target admission is no longer current and reserved")

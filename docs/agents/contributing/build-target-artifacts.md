# Target artifact staging store

`lib.builds.target_artifacts.BuildTargetArtifactStore` is an internal bounded
backend for retaining a verified externally built bundle on a deployment
target. It does not implement transport, setup or command enablement. The
caller must reserve a `DeploymentAdmissionStore` operation before staging.
Authentication, application authorization, current policy, stream deadline
supervision and activation remain caller responsibilities.

## API

```python
store = BuildTargetArtifactStore(
    "/var/lib/basaltwater/target-artifacts",
    max_records=128,
    max_bytes=64 * 1024**3,
)
receipt = store.stage(
    operation_id,
    generation,
    validated_request,
    application="web",
    owner=authenticated_principal,
    bindings_sha256=authorized_bindings_digest,
    artifact_sha256=bundle_sha256,
    artifact_size=bundle_size,
    source=bounded_binary_stream,
    admissions=admission_store,
)
```

The root must already exist as an effective-UID-owned `0700` directory. Its
canonical path is opened component by component without following symlinks;
ancestors must prevent untrusted rename access. A trusted sticky parent such as
`/tmp` is allowed when it protects the trusted-owned child. The stable private
lock and initialization witness are store-owned. Keep them and retained files
together; do not replace the lock while the store is in use.

`application` is explicit because the target application identity is not part
of a build request. The request is parsed with `parse_build_request()`. The
intent stores only its canonical digest and source identity, not commands,
environment values, secrets or local paths.

`stage()` checks the owner, application, operation, generation, request digest,
source identity, target bindings, current desired generation, cancellation and
expiry through `admissions.status()` before it reads a new stream. It writes an
exclusive durable intent before reading bytes or creating the partial bundle.
It reserves the declared wire size, the request's maximum expanded artifact
bytes, one maximum descriptor, and bounded intent metadata. The stream is read
in chunks no larger than 64 KiB, must match the exact declared size and SHA-256,
and must reach EOF with no trailing bytes.

The staged bytes are checked with the existing `unpack_artifact()` using the
actual validated request. Verification uses a private temporary tree and does
not execute bundle content. After verification, the store checks the admission
again before publication and once more before returning the receipt. Publication
uses a no-replace rename, a read-only `0400` bundle, file and directory syncing,
and a small durable ready marker. The receipt contains operation/application/
request identities, generation, source and bindings digests, artifact digest,
and size; it contains no private filesystem path.

The receipt is an internal staging result, not authorization to activate. The
trusted caller should use the same artifact digest with
`DeploymentAdmissionStore.activate()`. Its action callback runs under the
admission lock and can open the exact staged bytes through:

```python
with store.open_verified_bundle(
    operation_id,
    generation,
    validated_request,
    application="web",
    owner=authenticated_principal,
    bindings_sha256=authorized_bindings_digest,
    artifact_sha256=bundle_sha256,
) as bundle_path:
    return activate_release(bundle_path)
```

The exact accessor signature is:

```text
open_verified_bundle(
    operation_id: str,
    generation: int,
    request: object,
    *,
    application: str,
    owner: str,
    bindings_sha256: str,
    artifact_sha256: str,
) -> Iterator[str]
```

The trusted caller must already hold the admission activation lock and have
checked current admission and application policy. The accessor intentionally
does not call `admissions.status()`, avoiding an admission-lock/staging-lock
inversion. It checks all supplied identities against the protected staging
intent, derives size and reservation from that validated intent, verifies the
published file's type, mode, link count, stable identity, size and full hash,
then yields its protected path while holding the staging lock and read-only file
descriptor through activation. It checks the named file identity again as the
context exits and accepts no path from the caller. The admission
activation method still rechecks reservation state, generation, expiry,
cancellation, request, bindings and the same artifact digest before invoking
the callback.

## Replay, retention and recovery

An operation ID can bind to one owner, application, generation, request/source,
bindings digest, artifact digest and size. A replay without a source is allowed
only for a ready published bundle. If a stream is provided, replay also
consumes it and verifies its exact size, EOF and digest. Before success, replay
checks retained file identity and hash and runs `unpack_artifact()` against the
request again. A different digest, size or identity is rejected without
overwriting the retained file. An exact completed admission may replay its
already staged artifact; a completed admission cannot start fresh staging.

Each unretired intent counts toward `max_records` and keeps its full reservation
against `max_bytes`, including after a failed or partial upload. Local
[role-aware maintenance](../../storage/host-maintenance.md#managed-build-payloads)
can retire proven superseded completed bundles; current and uncertain releases
remain protected.

An interrupted upload can leave the intent alone or an intent and a file
shorter than the declared size. With the same current reservation and exact
intent, the controller resends the entire stream. Under the store lock, the
target compares the retained prefix byte for byte before appending. It checks
the full size, EOF, digest, archive and admission again before publication.
This uses the original reservation and payload slot.

A file at the declared size without a completed stage, failed archive
verification, missing ready marker on a published bundle, or uncertain
post-rename directory sync requires inspection.
The store preserves this evidence and refuses to replay or rebind it.
A ready-marker write or sync failure adds a retained uncertainty marker when
the filesystem still accepts writes; that operation also requires
reconciliation.

A stage that runs out of space or quota before acknowledgement is withdrawn:
its partial bytes, verification tree and intent are removed. The same operation
can stage again when there is room. Intents and markers are published whole
through `create_file_durable()`, so a full disk or crash cannot leave a partial
record that blocks other applications. Replay unpacks a scratch copy beside the
retained bundle. A leftover copy is removed by the next replay or retirement.

The lock witness and directory scan also reject retained bytes whose intent or
initialization evidence has been lost. Preserve all evidence for operator
reconciliation; this store has no reset or repair API.

`retire_bundle(operation_id, expected_revision=None)` is an internal local
primitive. Its caller must hold storage/target maintenance and admission ownership,
prove completed supersession from the installed registry, and exclude unfinished
conversion/setup/activation. Preview verifies intent and bundle hash; apply
requires its exact revision. A bound `.retiring` marker is durable before unlink,
followed by directory sync and a bound `.retired` completion marker. Only completed
retirement reduces logical charge to four conservative metadata blocks and
releases a payload record slot. Pending retirement keeps the original
reservation and slot. Scheduled collection defers pending retirements for exact
local recovery, which repeats reference checks. Retired IDs count toward the
separate 4096-record store history bound and cannot recreate or open bundles.
No typed SSH action exposes this primitive.
Maintenance opens existing locks/witnesses without initializing missing evidence.

The transport must bound stream read time. The store does not prove artifact
provenance, authenticate a principal, authorize a target application, validate
runtime compatibility, run isolation, protect against a malicious process
under the same effective UID, or roll back activation side effects. It must be
wired only after those surrounding contracts are designed.

# Controller remote-build setup

`lib.builds.setup.run_build_setup(config, *, apply_setup)` composes a saved
builder, pinned sources, minimal target enrollment, delivery and final artifact
profile setup. The public `run_remote_setup` selected-builder branch calls it
under the controller's existing setup-target lock. Without a selected builder,
ordinary setup preserves its existing flow. See the operator
[selected-builder guide](../../services/deployments.md#build-on-a-saved-builder).

Both controller CLI entrypoints validate selected-build configuration before
provisioning or starting a guest, resolving credentials, or saving setup state.
Patch and saved deploy use the same check. Unsupported profile options and
invalid target enrollment therefore leave the saved setup and guests untouched.
Source preparation and live builder/target checks still run at execution; this
early configuration check does not establish source or host readiness.

`lib.builds.enrollment_cli.prepare_cli_build_enrollments()` runs once before
provisioning, credentials or saved-state changes, after patch merging. Builder
`--build-project` and initial target `--build-on` without enrollment compile
pinned sources into existing decoded enrollment fields. `--build-target-auto`
explicitly regenerates target grants from the merged deployment set. Temporary
inputs are always removed; saved deployments reuse their enrollment snapshot.
The CLI and optional draft script share `lib.builds.enrollment.generate_enrollments`,
the existing source preparation, ordinary root/identity helpers, strict policy
parsers and delivery planner. Generated flags are controller-only inputs, not
new target configuration fields. Additive updates preserve unrelated authority
and unmodified ceilings; custom root or project moves refuse. Pre-generation
selection validation permits absent enrollment, then the normal runtime check
requires the complete validated result.

The flow requires an enrolled saved builder and controller-local SSH
identity/trust files. Explicit policy files remain available. Selection resolves an
exact, case-insensitive unique saved host, friendly name or tag, then binds the
selected public companion to its enrolled endpoint principal. The selected
target key must authorize both root setup and typed target enrollment; builder
keys stay on the controller. Read-only
platform checks require Debian 13 x86-64 and refuse unfinished setup or legacy
enrollment before bootstrap. Selected-builder failures never fall back to a
target build. Custom steps, build-host roles, legacy app-server roles, explicit
build toolchains and network activation are outside
this flow. App-server steps weaken the trusted deployment parent permissions;
network activation cannot yet carry the verified address back to saved selection.
Targets must be remote, explicitly `vm` or `hardware`, with profiles restricted
to `server_lite` and `server_web`. See [saved selection](build-selection.md) and
[selection configuration](build-selection-config.md) for identity and replay rules.

Web targets can use the default SSH rate limit. If the profile declares trusted
SSH sources, the read-only platform probe verifies that they include the
controller address observed by the target. Minimal enrollment applies the
requested sources to an active firewall before installing typed transport
access. Resolved generic sources are carried into bootstrap arguments.

Cloudflare and SSL use the ordinary profile steps. Minimal administrative
bootstrap separately saves protected serving settings under the target releases
root in `routing.json`, with an initialization witness. Activation and retained
refresh reuse these settings, keeping Cloudflare origins HTTP without redirects;
direct SSL reuses installed certificates during delivery and uses the shared
scoped certificate setup during administrative replay after web firewall setup.
Missing certificates leave HTTP routes until that final profile succeeds.
Build requests cannot change this policy. Missing initialized policy or a local profile mismatch
refuses with controller guidance before replay changes applications.

Root preflight, enrollment bootstrap and final profile uploads use the resolved
target endpoint's explicit identity, port and workspace host-key pins. The shared
SSH builder runs inside `strict_ssh_transport` for each setup primitive call.
Matching root commands share one private OpenSSH connection for the run. The
typed builder and target clients each open their own pinned connection and run
one SSH session per request. Each control socket lives in a separate mode
`0700` directory and is scoped to its authenticated endpoint and user.
Ambient SSH configuration is ignored. Losing the connection fails the request
without redialing or replaying it. See the [build client](build-client.md) for
credential handling and connection cleanup.
Cloudflare setup prompts use the controller terminal and the framed setup
stream. The SSH child uses batch authentication and an isolated process group.

[Source preparation](build-setup-sources.md) accepts HTTPS committed
source with an explicit tracked `basaltwater.json`, pins complete revisions and
verifies manifest/snapshot identity. [Planning](build-setup-plan.md) supports ready
static outputs, Go/Node/Python builds and self-contained native services with
declared or safely inferred exports. Runtime selection honors explicit
`build_runtimes`, or shared source-marker inference recorded on the pinned
checkout. Approved service arguments, environment, managed working directories,
SQLite backups, UDP and fixed ports reuse ordinary manifest deployment.
Interpreter services, Godot, environment files, unmanaged runtime paths,
alternate proxy settings and publishing workflows remain unsupported.
Manifests may also declare `ci`; delivery runs only component build commands,
not CI steps. CI-only manifests cannot be deployed.
The target grant must match the complete component route and runtime map; its
project selects the builder grant.

Before target bootstrap, the controller checks manifests, source identities,
application grants, tool availability and limits. It also checks aggregate
retained artifact storage when the installed target can supply it. A read-only
probe checks the managed builder unit and uses a nonblocking shared flock to
distinguish a held slot from an interrupted lease. It also observes the host
drain. Setup refuses a confirmed block before enrollment. During a prolonged queued wait, it samples the worker
again and stops on a stopped worker or an interrupted lease, retaining the
acknowledged job and target admissions. The supervised builder checks
project-specific Node pins, engines and package managers when it starts each
build. Dry runs prepare sources in a disposable private directory under the
configured controller workspace and perform read-only SSH probes.
The target probes check the saved Cloudflare tunnel selection and credentials
file availability, and refuse an unfinished Nginx transaction or a same-named
unmanaged site before delivery. For a source-built profile, they compare the
planned cohort with enabled Basaltwater-generated route prefixes for domains
being republished. They exchange route identities only and do not upload the
runtime or copy full profiles, credentials or Nginx configuration.
The logical staging probe reads the managed target artifact store through the
installed runtime under exclusive target ownership. It uses retained charges
and unretired payload records, including incomplete intents, and compares the
total planned reservation and new record count with the proposed enrollment
limits. A pristine store can be observed without initialization. The stage
operation still enforces its limits under the artifact lock.
Controllers, builders and targets are expected to run the same release or clean
source revision; preview commits can share a package version. The probes import
the controller's module names from the installed runtime and have no fallbacks
for older ones. The target probe runs before setup uploads the new runtime: an
import failure produces a warning and skips the target logical capacity
observation. A builder worker import failure warns that worker status
was not checked; the separate builder logical capacity inspection is still
required and can refuse. These probes do not compare version numbers, so a
successful import does not establish matching versions. A measured filesystem
shortfall still stops setup, and staging refuses an artifact over the enrollment
limits. `--retry-build-setup` can then reuse completed builds.
Physical admission probes target and builder roots (including installed custom
roots), deployment parents and temporary mounts, aggregating concurrent allocation
by device with byte/inode reserves. Target admission counts every new staged
bundle and live release, plus the largest temporary allocation on each device.
Staging verifies beside the bundle. Activation and final profile reconciliation
rename the verified tree into release staging when both locations share a mount.
Separate mounts allow the verification and replacement trees to coexist, so the
budget includes both. Existing releases already consume observed space. Controller
delivery also checks inodes.
For apply, a target filesystem or logical staging shortfall can trigger one
maintenance invocation over pinned administrative SSH before uploading a
runtime or creating delivery intents. The trusted installed runtime takes
target setup exclusion and rechecks filesystem identities. It reclaims
disposable storage under exclusive storage ownership for physical shortfalls,
then releases that lease before calling the target bundle collector. The
collector takes its own storage and target locks and can retire proven
superseded bundles without waiting for the daily retention age. A physical
shortfall triggers bundle retirement only if the artifact filesystem needs bytes.
Current releases and unfinished operations remain protected. The controller
measures capacity again after cleanup returns. A missing or busy installed
runtime can defer the pass, and an unconfirmed cleanup exit stops setup.
Builder probes stay read-only.
Source preparation checks reserve inodes before Git work and continues bounded
storage monitoring. Estimates use declared ceilings and include builder export
packaging; they are not disk reservations. Refusals before remote intent dispose
of their temporary attempt unless source-process cleanup is uncertain.

Non-dry setup stores private attempts under the controller workspace's
`build-setups/HOST-HASH`. [Automatic retention](build-setup-history.md#automatic-retention)
archives older attempts without their payloads before each new one, so the limit
of 32 active attempts per host is only a safeguard. `prepared.json` retains exact build requests,
serving projections, pinned snapshot paths and idempotency keys. The durable
`setup.json` guard precedes bootstrap and records phases through final profile
application. Delivery uses its own separate empty directory and receipt.
The separate completed-payload collector can reclaim sources, bundles and
extraction trees of one attempt sooner while preserving this metadata. Root host
timers do not sweep controller workspaces; the owner's daily cache maintenance
does. After the host guard clears, setup copies new bundles to the
[build cache](build-reuse.md). A problem there is printed and never fails the setup. Preflight observations live in private `storage.json`;
handled failures add phase/category-only `failure.json` without exception text.
For an SSH connection failure, the CLI also displays the fixed connection
diagnostic alongside the reconciliation message.
After acknowledged final profile success, a private per-attempt
`profile-success.json` preserves the exact completed intent before the host
guard clears. Receipt persistence failure keeps the guard authoritative.
New directory entries are synced through their parents before bootstrap can
start, so a crash cannot discard the hierarchy containing acknowledged intent.

Minimal enrollment preserves the previous successful saved profile. All
reservations precede submission, all verified artifacts stage before the
first activation, and activations remain sequential. Final setup receives
transient expected release identities, excludes reenrollment, and must validate
those identities and their current completed admissions under target maintenance
ownership before beginning the setup operation or applying any profile step.
One-time bootstrap captures protected serving configuration and persistent
directory identities before enrollment. Final guarded setup checks expected
identities again on exit and completes that snapshot only after captured route
bindings and data-directory identities agree. See the
[conversion procedure](../../services/build-operations.md#switch-an-existing-source-built-target)
for snapshot limits and maintenance-window behavior.
The maintenance lease spans the final profile and local response. Expectations
remain transient and are rechecked during retained artifact reconciliation; see
[activation and guarded replay](build-target-activation.md#artifact-mode-setup-replay).
The target saves artifact mode; it receives no saved-builder reference or builder
credentials. Local refresh reconciles installed descriptors and retained bundles
without a builder, source fetch or compiler. Missing or unsafe inputs refuse
with controller guidance; they never trigger a target build.

Failures or interrupts after the bootstrap intent retain the guard and evidence
if delivery cannot continue safely. On a typed stage storage refusal, the
controller checks the exact reservation, runs target-only storage recovery,
then tries the same upload once. A completed delivery followed by a failed
profile still requires reconciliation. Controller capacity checks do not reserve
blocks against concurrent consumers, quotas or inode exhaustion.

`setup --resume-build-bootstrap` explicitly reuses an initial conversion that
stopped before enrollment. Under controller setup and operation ownership, it
matches the reconstructed profile digest and saved builder, verifies the
retained deployment plans and snapshot digests, and repeats route and capacity
preflight with the normal target cleanup recovery. The pinned target probe requires an absent enrollment
and conversion snapshot and no unfinished setup. The controller keeps the
operation ID and records the resumed bootstrap in its phase history. Delivery
uses the retained plans and keys. A journal which reached delivery or profile
application cannot resume bootstrap.

## Resume delivery before activation

Use the Basaltwater release or source revision that started the setup.
`setup --retry-build-setup` can resume delivery that stopped after reserving every
application and before submitting one, or while waiting for an
acknowledged build, downloading or verifying an artifact, or staging it.
It matches the profile, builder and prepared plan digests and reopens the same
delivery checkpoint under ownership. For a download or verification checkpoint,
it confirms that the original build still reports the recorded artifact digest
and size. It hashes a retained bundle or downloads the exact artifact if the
bundle is absent. If an unpacked tree exists, it verifies the bundle in a clean
temporary directory and keeps the original tree for inspection.
The existing target enrollment, conversion and serving policy must match.
The controller checks every original reservation before continuing. When a
reservation has expired, the pinned root path checks the entire cohort again
under target setup, maintenance and admission ownership. It renews only still
desired, unactivated reservations, extends each expired lease by at most one
hour, and changes no other ledger fields. The controller confirms the new
status before staging. Already acknowledged stages are reused. The interrupted
stage sends the same artifact and IDs, and any remaining builds use their
original prepared plans. The [target store](build-target-artifacts.md#replay-retention-and-recovery)
compares a short upload with the retransmitted bytes before continuing.
Uncertain activation or conflicting publication evidence requires reconciliation.

The same flag handles a verified failed, expired or cancelled build, or an
unadmitted submission, before activation. Under the controller locks it
validates the retained profile, source identities and delivery journal. It
checks the terminal request on the selected
builder or checks for absence of both the job and the input via pinned root
SSH. It verifies every recorded target admission before cancelling any.
The controller pins the replacement sources and repeats their physical and
logical capacity preflight before cancellation, subject to the target import
warning described above.
If either preflight or cancellation fails, the existing setup marker still
identifies the previous delivery.
Cancellation accepts already cancelled admissions so a lost reply can be
checked on a subsequent retry. The target must have existing enrollment and
conversion state, matching serving policy, and no unfinished setup or
activation. The setup marker switches atomically to a newly prepared attempt
with newly pinned sources and delivery IDs. The existing enrollment supplies
authority for the new delivery and remains subject to the normal preflight
and final-profile checks.

## Offline unfinished-setup inspection

`lib.builds.setup_recovery.inspect_build_setup_recovery(journal_path) -> dict`
projects only local metadata for an existing unfinished controller setup. From
the controller checkout or installed environment that started the setup, run as
the evidence owner and use a canonical absolute `setup.json` path in its original
protected host directory:

```bash
python3 -B -m lib.builds.setup_recovery --journal /absolute/workspace/build-setups/HOST-HASH/setup.json
```

The `-B` startup flag (or startup `PYTHONDONTWRITEBYTECODE=1`) is required for a
read-only CLI invocation. Python imports `lib/__init__.py` before the module can
run; ordinary module imports and plain `python3 -m` retain normal bytecode-cache
behavior. The CLI refuses with `bytecode_enabled_use_python_B` when bytecode is
enabled, but that refusal cannot undo earlier package import cache writes. The
API promises unchanged evidence, not a globally write-free Python interpreter.

The inspector opens only the unfinished setup marker, the associated attempt's
`prepared.json`, and, when applicable, `delivery/delivery.json`, its `.last.json`
and `receipt-FIRST-IDEMPOTENCY-KEY.json`. It does not read the setup's rotating
last result, sibling attempts, source trees, snapshots, artifact bundles, logs,
credentials or remote files. Prepared requests are parsed to validate their
canonical digest and exact request/source/deployment/replay identities; command
and environment values are never projected. Payload contents remain unverified.
It never initializes an accessor or creates, repairs, syncs or removes a file,
directory, lock, journal or witness. It supplies no resume/reset, replay, retry,
cancellation, retention or deletion operation.

Directory traversal uses no-follow descriptor-relative opens from `/`, trusted
root/effective-UID ancestors (including trusted sticky parents), and owned
`0700` host/attempt/delivery directories. Evidence and stable lock files must be
effective-UID-owned, single-link regular `0600` files. Stable operation locks
must already exist and be empty. They are opened **read only** and locked
exclusively without waiting, setup first and then delivery, until validation and
projection finish. No `OperationStateStore` instance or ownership method is used.
Descriptor and directory-entry identities, modes and owners are rechecked before
returning, including absent optional entries. Files also pin links, sizes and
mtime/ctime; unrelated children may change ancestor directory timestamps.
Read access may update atime. This does not defend against a malicious process
with the same UID or establish an atomic snapshot against uncooperative writers.

Reads are bounded to 32 MiB for prepared metadata, 1 MiB per operation document,
and 64 KiB for the deterministic receipt; each read chunk is at most 64 KiB.
Only schema-1 producer records, at most 16 distinct application/request/key
identities, and supported fixed fields/phases are accepted. Duplicate JSON keys,
invalid encodings, oversized records, unsafe paths/files, changed identities,
conflicting acknowledgements/receipts and missing required evidence refuse.
During bootstrap (including its handled failure), absent delivery is legitimate
and reported as unknown. If delivery preflight acquired the delivery lock and
no journal, last result or receipt is present, the inspector reports the prepared
request IDs and unknown delivery outcomes. A missing delivery directory or lock
after setup records `delivering` still causes a refusal. An incomplete or
inconsistent recorded delivery also causes a refusal.

The schema-versioned JSON projection is at most 64 KiB including its newline.
It contains `setup`, `delivery` and ordered `applications`: local phases/status,
internal controller operation IDs, prepared/profile digests, application/project,
exact request/source/deployment digests, original request IDs/idempotency keys,
known admission operation/generation/bindings, artifact identities, locally saved
stage/activation acknowledgements and unresolved intents. `reused_from` names the
build request that made a [reused artifact](build-reuse.md). Unknown IDs are JSON
`null`, including a lost reserve reply; there are no generated replacement IDs.
No arbitrary paths, raw contexts, commands, environment values, credentials or
executable recovery instructions enter the report. `remote_state` is always
`unobserved` and `payload_contents` is always `unverified`. A completed local
acknowledgement or successful last result does not establish current remote state
or clear an unfinished guard. Markers retain precedence over last results.

The API raises `BuildSetupInspectionError` with a fixed `code`: `busy`,
`unavailable`, or `invalid_evidence`. The CLI exits 0 with the report on stdout,
or 2 with a bounded schema-versioned JSON error on stderr; argument errors use
`invalid_arguments`. Errors expose no evidence contents or supplied paths.
Focused temporary-fixture tests include the real controller SIGKILL window,
lost acknowledgements, final-profile failure, unchanged evidence metadata,
forbidden effect calls and a cold package-copy CLI/no-bytecode subprocess proof.
They do not observe a live target or establish remote recovery coverage.

Selected native qualification covers public HTTPS source preparation, a saved
builder and fresh Debian target, static and Go artifact delivery, guarded final
profile setup, verified HTTPS routes, retained target-only reconciliation and
idle reboot without target compilers. Controlled enrollment also waits through
an APT lock. This does not qualify all crash/restart boundaries, packaging
variants or profiles; see the [coverage map](../../plans/testing-coverage.md).
Mocked checks and read-only dry runs remain separate evidence.

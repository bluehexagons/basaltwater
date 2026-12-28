# Shared build hosts and artifact deployment

Debian build hosts support independently selected on-demand SSH builds, signed
webhook builds and GitHub Actions. The roles share one supervised heavy-job
slot. Validated exact-request nested runner builds can reuse the parent lease.
See [build systems](../services/build-systems.md), [runner operation](../services/github-runner-operations.md)
and the [build architecture](../agents/contributing/build-architecture.md) for
usage and contracts.

A controller can select an enrolled builder independently of the target. The
controller retains its own credentials and relays verified artifacts to the
target. Ordinary deployments without builder selection build on the destination.
Selected native setup, conversion, mixed work, nested cancellation, drain,
saved rerun and reboot are covered in the [coverage map](testing-coverage.md).
[Native recovery checks](../testing/evidence-build-ci.md#process-loss-and-scratch-recovery)
cover worker loss with mounted scratch, settlement after a reboot and a failed
terminal write on a full ext4 ledger filesystem.

## Remaining qualification

- Exercise more crash timings, lost responses and interrupted transfers across
  controller, builder and target. Qualify inode exhaustion at the job ledger
  and physical storage exhaustion during scratch allocation and log writes.
  Preserve exact operation identities and keep the last working release
  available. Use the [conversion and retention plan](build-conversion-storage.md) for
  application-preserving transitions and record retirement.
- Extend provider bootstrap and [GitHub event and registration checks](github-runner-support.md).
  Recheck authorization after waiting, verify denied jobs execute no steps,
  and retain capacity while owned children may still run.
- Qualify full selected-builder deployment with
  [target-owned runtime bindings](deploy-secrets.md), native interpreter
  services separately, and affected ordinary deployment paths.

## Later work

Webhook-triggered deployment, upstream status checks and publishing require a
separate authorization and recovery contract. Preserve signed-event verification,
repository/branch grants, deduplication and pinned source. Reserve permitted
target intent before building and recheck it at activation. Report build and
publication outcomes separately.

Extend panel controls through existing typed operations and reviewed actions
when required by a concrete workflow. The panel must remain independent of
execution. [Native Windows build adapters](windows-support.md), untrusted
jobs and distributed scheduling need their own qualification.

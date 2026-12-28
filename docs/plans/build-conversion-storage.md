# Web-target conversion and build storage lifecycle

Selected-builder setup checks physical bytes and inodes across controller,
builder and target, budgets the staged cohort and captures a start-of-conversion
inventory. The [reference conversion](../testing/build-projects.md#populated-six-application-conversion)
preserved data on a populated Debian target. Sequential activation can cause
downtime. Follow [build operations](../services/build-operations.md) for the
conversion and recovery procedures.

Builder and target maintenance use role-aware retention. The controller has an
explicit preview/apply collector. Current target bundles, active/uncertain work
and recovery metadata remain protected. Releasing payloads does not reclaim
ledger slots or remove replay identities.

## Next work

1. **Conversion recovery and physical limits.** Small tmpfs sweeps cover byte
   and inode shortages during [release activation](../../tests/test_deploy_storage_limits.py)
   and in the [target and builder stores](../../tests/test_build_storage_limits.py).
   Next, qualify a populated disposable target, separate builder and controller
   on small ext4 filesystems with reserved blocks. Include shortages during
   conversion, target registry publication and final setup. Recheck free space at
   allocation boundaries. Include all overlapping copies and protected data in
   reported peaks.
2. **Verification before completion.** Extend pre-mutation comparison of
   installed/proposed roots and service identities. Verify every intended HTTP
   route, direct listener and service/data identity after conversion, including
   siblings sharing a domain. Retain the exact converted/unconverted inventory
   and redacted refusal cause when partial effects remain. Restore serving
   configuration and application data through their own recovery contracts.
3. **Extend collection policy.** Reuse existing preview/apply primitives for
   controller scheduling and configurable inode policy. Bound each pass with
   explicit age, free-space, work and storage budgets. Revalidate selection and
   references under existing locks before deletion. Exercise stale previews,
   cleanup/build races and interruption before/after unlink and directory sync.
   Leave current installed artifacts and uncertain owned files protected.
4. **Replay-safe record retirement.** Define compact retained identities,
   authorization scope, generation high-water marks and exact retry behavior
   before reclaiming slots. Reject retired replays without recreating work.
   Qualify sustained multiple-application runs beyond today's record limits
   and record actual payload and metadata headroom.

Runtime removal needs a separate explicit operation verifying installed
services, running executables, project pins and unmanaged references. Never
treat a build conversion or download receipt as authority to remove an
installed runtime or its recovery inputs.

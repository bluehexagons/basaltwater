# Game testing handoff requirements

Read the [handoff scope](next-cycle.md) and repository authority before applying
these checklists. Keep filled records in private state.

## Required reading and exposure (NC-03)

Identify the controller/context, current authority and task entry point. For
each required source record its role, SHA-256, character length, explicit
dependencies and required image IDs. Track half-open ranges emitted, ranges
actually received, reported exposure and unresolved content separately.
Reject cycles, missing or changed sources and closure outside the consuming
project's approved bound. A fresh context needs its own evidence of exposure.

Use [preflight and digest-pinned instruction paging](../../workstations/desktop-evaluation.md#compact-read-only-preflight).
Each invocation accepts 16 instruction files and each page emits 4,000 Unicode
characters. Reconcile outer truncation and invalidate stale dependency evidence
before changing settings or launching the application.

## Linked successors and attempts (NC-04)

Use `run context` for a nonterminal ledger. Leave terminal ledgers immutable.
Before linking a successor, validate the ancestor chain for cycles, duplicate
IDs, mismatched root and match IDs and changed hashes. In a private continuation
note, pin the predecessor bytes, same match ID, original clocks/deadline,
authority, reason, actual model/controller exposure, start accounting and input
delivery/effect uncertainty. Carry the original deadline through the successor.

These fictional commands illustrate a continuation with 80 seconds remaining.
Use actual remaining allowance and the resulting artifact path.

```bash
basaltw desktop evidence run show /absolute/private/predecessor/run.json --json
basaltw desktop evidence run start --run-id recovery-b --match-id match-a \
  --phase recovery --hard-seconds 80 --output /absolute/private/recovery-b --json
basaltw desktop evidence run checkpoint /absolute/private/recovery-b/run.json \
  --context controller-b --artifact /absolute/private/predecessor/run.json \
  --artifact /absolute/private/continuation.md \
  --note 'Same match with root deadline and parent digest in continuation note' --json
```

Checkpoint artifact references are paths. Retain and verify the pinned bytes
separately. See [run receipts](../../workstations/desktop-evaluation.md#durable-controller-checkpoints).
Report segment and original elapsed separately and preserve unsupported clocks
after reboot. Count the observed match start once. Keep unknown delivery, missed
inputs and setup-only failures visible and inspect rather than replay. The
[corpus contract](../../workstations/learning-corpus.md) requires each included
segment of a match to agree on start UTC and condition ID. Exclude incompatible
condition segments from a fixed comparison with an explicit reason.

## Results, session closeout and timing (NC-05/06/08)

An independent reviewer verifies terminal values and evidence meaning even when
all PNG hashes match. Preserve the original report and record any correction
with its evidence, author and unresolved ambiguity in the private handoff.
Use the [learning records](../../workstations/learning-records.md) for field
observations and references.

Run [recorder closeout](../../workstations/desktop-evaluation.md#recorder-inventory-and-closeout)
for each segment. The private summary links canonical paths/hashes, each
verification result, truncation/uncertainty, rotation gap and each owned
resource's prior state, intended restoration and observed outcome. Prior closeout
references must belong to the same recording. Track normal quit, selected
process absence, launcher completion, sync, ownership, permissions and portal
grants separately.

Measure instruction emission, preparation, input finish, capture, controller
gaps, match finish and cleanup with source fields, units and clock scope.
Exclude overlaps and cross-boot monotonic subtraction. Distinguish the displayed
game clock, elapsed time, declared active time and proven provider intervals.
Leave unavailable settings, usage and timing unknown.

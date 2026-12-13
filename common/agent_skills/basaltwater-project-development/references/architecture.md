# Architecture and stack choices

Start with a representative request, the failure that would hurt most and
the people who will operate the result. Trace reads, writes and recovery.
Keep a working stack when it meets those needs. For a costly decision record
the constraint, credible alternative, test and condition for reconsideration.

## Choose a boundary

- Put rules and state transitions behind a small interface. Keep transport,
  storage, clocks and external tools at the edges where failures can be
  reproduced. Reuse the same operation across a CLI, UI and worker.
- Start with one deployable and modules organized by responsibility.
  Split a process for a real isolation, scaling, ownership or release need.
  Identify the new network failure, data owner and recovery path first.
- Keep short work synchronous. For work that must survive a disconnect,
  persist an operation ID and state before acknowledging it. Bound attempts,
  time and concurrency. Reconcile ambiguous outcomes before repeating a
  side effect. [Retry example](guided.md)
- Give each fact one authoritative writer. If state and an event must
  agree, commit both in one transaction and make delivery replayable.
  Define how a new consumer handles older records and unknown fields.

## Pick a small stack that fits

| Constraint | Starting point | Prove it with |
| --- | --- | --- |
| Mostly public content | Static or server-rendered HTML, CSS and focused enhancements | A cold deep link, slow assets and a keyboard path |
| Interactive workspace | Existing framework or TypeScript with a supported build tool, explicit URL and server state | Back, reload, stale response, failed save and narrow layout |
| Host tool or service | Supported Python for existing automation, Go for a portable binary when deployment warrants it | A clean install, real target permissions, cancellation and actionable errors |
| Local state on one machine | SQLite with short write transactions and a consistent backup | Concurrent readers, a contending writer and a restore |
| Concurrent writers across machines | A supported PostgreSQL release with owned migrations | Pool limits, conflicting updates and a restore under the target version |

Use the project's lockfile and toolchain. Check [current support and platform constraints](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/project-standards.md#select-supported-components)
before committing to a new runtime. A development server can hide asset
paths, caching and routing defects. Test the production artifact locally.

## Rehearse the change

1. Pick a thin path through the real boundaries. Test it on representative
   data, including a failure after a partial write or lost acknowledgement.
   Mock external effects in unit tests and isolate integration fixtures.
2. For mixed versions, deploy readers that understand both formats before
   switching writers. Verify backfill and rollback before retiring the old
   shape. For a deliberate clean break, name the minimum version, export or
   reset procedure and the point where rollback requires a restore.
3. Verify the shipped artifact with the same config shape as its target.
   Give operators a bounded way to distinguish stale code, unhealthy
   dependencies and rejected input. Correlate by operation ID without
   logging private payloads. Test cancellation and recovery as well as success.

[Retry design](https://aws.amazon.com/builders-library/making-retries-safe-with-idempotent-APIs/)
· [Rollback during a staged deployment](https://aws.amazon.com/builders-library/ensuring-rollback-safety-during-deployments/)

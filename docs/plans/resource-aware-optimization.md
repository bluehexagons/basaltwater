# Resource-aware optimization

The prepared basic development loop has selected native Debian qualification
on **1 vCPU and 1 GiB RAM**. The covered test suite runs serially. Larger
allocations can overlap independent Make checks with the single covered suite.
Use the [bounded benchmark](../../scripts/benchmark_development.py) and
[measurement guide](../agents/contributing/benchmarks.md) for comparisons.
Managed test pools, aggregate admission, new caches and additional heavy build
slots remain proposals.

## Basic-development qualification workload

Use a real 1 vCPU / 1 GiB no-swap Debian guest with a prepared checkout, isolated
development environment and installed wheel. Test version, root/setup/network
help and installed Bash completion. Run the smoke suite and separate
`tests.test_validation`, `tests.test_network_setup` and `tests.test_atomic_io`
selections. Edit, search and save a roughly 10 KiB file in nano during a focused
run. Record exact revisions, selected tests, skips and unavailable telemetry.
Keep this offline selection reproducible with empty or disabled application
caches. Qualify first install, full validation, T3 and browser/build workloads
on separate fixtures.

| Signal | Budget |
| --- | --- |
| CLI and installed Bash completion | p95 ≤2 seconds, at least 20 samples per operation |
| Nano search/edit/save | ≤1 second per measured interaction, with saved text verified |
| Test runs | Smoke ≤15 seconds and each focused selection ≤5 seconds, three samples each |
| Guest headroom | ≥256 MiB `MemAvailable` sampled every 50 ms, independent of child RSS |
| Swap, OOM and pressure | No swap or OOM counter increase; full-stall rate above 10% lasts ≤2 seconds |
| Captured output and scratch | ≤64 MiB growth, excluding prepared dependencies and checkout |

## Next work

1. **Measure the bottleneck on its actual workload.** Compare elapsed and CPU
   time, peak memory, disk/network traffic and pressure separately. Start
   with repeated setup archives, source I/O, unit reconciliation, repeated
   status observations and CI preparation. Keep cold/warm results separate.
   Add a prepared CI image or dependency cache only after repeated phase
   measurements justify its maintenance. Keep the full suite and exact
   artifact checks in CI.
2. **Qualify local test ownership before experimenting with workers.**
   The [Antistatic pilot](../agents/shared-project-tests.md) serializes
   foreground Linux runs for one account, checks the game lock, drains
   adopted children and retains uncertain claims. Its matching gate results
   are local evidence. General multi-slot admission remains open.
   Derive a grant from observed cgroup/affinity limits, memory and storage
   headroom, process limits, existing commitments and parent policy. Use
   `lib.agent.resources` for observations. Define a private coordination
   domain across checkouts and temporary roots. Register boot/start and
   process-containment identity before launch, and retain unresolved claims
   until descendants stop or reboot is verified. Unsupported coordination
   can allow conservative serial work. A known busy or damaged domain blocks
   conflicting work. Test changed namespaces, parent death, PID reuse and
   uncertain cleanup.
3. **Trial opt-in process workers.** Preserve module/class fixture lifetimes,
   budget nested subprocesses, and run every selected test exactly once.
   Propagate skips, coverage and failure outcomes, including worker loss and
   cleanup failure. Compare against serial on 2 vCPU / 4 GiB and larger
   reference guests, including smaller inherited limits on a larger host.
4. **Consider immutable input reuse when measurements justify it.** Define
   complete identity including bytes, modes, changes and deletions, scope,
   atomic publication, bounded storage and a cold/disabled path. Keep
   per-run arguments and credentials private and fresh. Keep admission,
   target authorization and recovery checks at their existing boundaries.
   Trial cold/warm/corrupt caches, concurrent readers and interrupted writes.

The [shared build-host plan](cicd-manifest-reuse.md) owns cross-role capacity
and nested leases. Qualify drain, restart, cancellation and uncertain cleanup
under the single-slot contract before considering multiple heavy slots.
Update the [coverage map](testing-coverage.md) with verified boundaries.

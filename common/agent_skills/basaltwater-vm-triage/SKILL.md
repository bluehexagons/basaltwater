---
name: basaltwater-vm-triage
description: Diagnose VM pressure and collect redacted support evidence.
metadata:
  managed-by: basaltwater
---

# VM triage

Start read-only with `basaltw agent doctor --capability host --json`.
Check home and root separately. Treat missing counters as unknown. Separate
capacity, current pressure and T3 health. Compare the same service invocation
and counter epoch. Peaks or exit codes alone cannot prove leaks.

[Select a probe](references/diagnostics.md) · [Support snapshot](references/diagnostics.md#support-snapshot)
· [Storage and retention](references/storage-cleanup.md)

Inspect only relevant signals. Diagnosis grants no repair, restart, pruning,
limit change or browser/graphics launch. Preserve workloads and caches.
Share only reviewed, redacted evidence.

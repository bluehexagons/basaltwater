# Continue testing on Proxmox

Use the [evidence summaries](evidence.md) and [coverage map](../plans/testing-coverage.md)
to choose a case. Verify host capacity, active tasks/locks, mounts, guest states
and SSH identity before allocating an isolated Debian guest. Record checkout
and installed revisions separately. Use a unique network identity and preserve
existing fixtures. A same-node snapshot establishes only same-node recovery.

## Shares & Data

1. Install a pinned candidate through normal setup with a non-root operator,
   verified HTTPS, separate approval identity and a real privilege broker.
2. Verify authenticated review, denial/cancellation, one-use approval, terminal
   worker output, case-sensitive filters, stale/stopped tasks and retained drafts.
3. Exercise one SMB permission lifecycle and selected mirror/PAR2 cases with
   disposable data. Check bytes and access. Use adequate parity for successful
   repair and verify that races and weak parity preserve the evidence.
4. Qualify recovery guards with an owned fixture. Reconcile target edits into
   the saved controller setup before rerunning. Repeat persistence and unattended
   export after approved reboot.

Use the [service procedure](../services/shares-data.md) and
[transaction recovery](../operations/transaction-recovery.md) for operation and
recovery. Interactive browser and actual privilege effects require their own evidence.

## Other open cases

| Area | Next qualification |
| --- | --- |
| Admin updates | Distribution services/kernel, additional maintainer hooks, process interruption. Confirm package data, service and approval effects. |
| Proxmox panel | Retain controller partial-body stalls. When transport work resumes, compare paired endpoint captures and keepalive versus close. Qualify native console, browser and full host installation separately. |
| Native storage | Scheduling, partial devices and network mounts on isolated disposable filesystems. Scope potentially uninterruptible I/O and retain mount guards. |
| Build and CI | Additional registered GitHub event and identity combinations, retained-store limits, process-loss and acknowledgement timing. |
| Physical or multi-host | Off-host restore, hardware/client workflows, multi-node clusters, power loss and physical disconnect require separate suitable fixtures. |

Keep original request IDs, scope, tested revisions, failures, outcomes and
cleanup in private evidence. Inspect uncertain outcomes before issuing another
operation. Update affected platform and coverage rows in place. Follow the
[release matrix](../release-qualification.md) for exact-candidate gates.

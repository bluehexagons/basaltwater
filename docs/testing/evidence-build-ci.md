# Shared builder and CI qualification

## Shared Debian build and CI host

Disposable Debian 13 guests at `550e8f7f` and `08c41ccb` qualified a combined
builder, registered Actions runner and signed webhook intake. Programmatic
webhook delivery passed signature refusal and duplicate suppression over
verified private HTTPS. Actions dispatch ran with restricted credentials, an
exact nested build reused parent capacity, older work then ran, and a busy
maintenance drain refused new work. GitHub cancellation eventually settled
the nested build and released scratch and capacity.

### Process-loss and scratch recovery

<a id="shared-host-crash-and-scratch-follow-up"></a>

Separate guardian and worker SIGKILL fixtures left retained ownership, blocked
later work and required inspected root recovery. The uncertain original request
was preserved. A bounded 256 MiB scratch exhaustion failed the owned job without
an artifact, removed scratch and released capacity. A fresh nested build then
completed.

On an isolated Debian 13 QEMU builder at `5db00a72`, killing the managed worker
left its build service active and its ext4 scratch mounted. Settlement refused
while the build service was active. After it stopped, settlement unmounted and
removed scratch, kept the log and recorded the job as `uncertain`. A second
case rebooted before settlement. The restarted worker had to be stopped while
the builder was still drained. In both cases the builder setup step cleared the
armed lease after reboot and the preserved queued build produced an artifact.
Requests entered through the guest-local builder input store.

In a separate run on that builder, exhausting writable blocks on the ext4 job
ledger filesystem blocked its terminal write after artifact publication and
scratch cleanup. The previous ledger stayed byte-for-byte intact. Settlement
continued to refuse while the ledger filesystem was full. After space was freed,
settlement recorded the job as `uncertain` and retained the bundle as evidence.
The follow-up build succeeded after the armed reboot and builder setup.

### Fresh provider bootstrap and shared host

Normal pinned cloud-image provisioning passed on a fresh QEMU guest. A previous
cloud-init failure identified an account name colliding with a Debian system
group. The corrected saved-role setup retained policy, role flags, runner
registration and service state through omitted-role rerun and reboot.
Post-reboot nested and ordinary SSH builds and retained webhook deduplication
passed.

### GitHub event coverage

<a id="real-github-event-follow-up"></a>

Actual allowed pushes and same-repository PR open, synchronize and reopen events
produced nested builds in one private repository. Unsupported closure and rerun
were refused before workflow steps. The actor, sender and author were the same
allowed person.

Organization/group and multi-repository registration, distinct actor/author,
fork/bot, expired token and panel enrollment remain open. Qualify more
process-loss and acknowledgement timings, retained-store exhaustion, interrupted
installation, public ingress and power loss separately. Publishing is beyond
this host's qualification.

## Automated validation

See the [contributor checks](../agents/contributing/checks.md) for automated
checks and the [release matrix](../release-qualification.md) for exact-candidate
gates. Use hosted CI for revision-specific results.

# Inspecting and recovering scrub findings

Update the controller's `basaltw` and rerun setup on the NAS before using these
commands. Commands read the NAS's saved scrub configuration; they do not start
a full-directory scrub or change its schedule. The default SSH account is
`root`, matching setup, and the saved SSH key is reused. Override it with
`--key PATH`; `--username USER` requires non-interactive sudo on the NAS.
Interactive SSH can prompt for an encrypted key. Use `localhost` to operate on
the local system as root.

## Inspect and verify

```bash
basaltw scrub status nas
basaltw scrub status nas --all --json
basaltw scrub inspect nas --file /srv/data/photo.jpg
basaltw scrub verify nas --file /srv/data/photo.jpg
```

`status` lists open findings, classification, first detection, last check, and
suggested action, plus the last full scan. Full scans and daily parity updates
are recorded separately. `--all` includes resolved records. If a configured
report is inaccessible, `status` still displays the other reports and exits
with status one. JSON output identifies the affected job with an `error` field.
`inspect` shows the saved
finding, file identity, and parity paths without running PAR2. `verify` checks
only the named file against existing parity and updates its finding; it does
not repair or regenerate anything. Healthy verification resolves an existing
finding. Missing parity is not considered verified health.

All file paths are **absolute paths on the NAS**, including backup paths.
Commands reject paths outside configured scrub roots, symlinks, and paths
inside the parity database. If multiple scrub jobs protect the same file, use
`--directory /srv/data --database /srv/parity` to select exactly one. These
selectors also filter `status`.

Classification uses PAR2's documented result codes, along with observations of
file changes during verification. The report retains up to 8 KiB of PAR2 output
per finding and the last 20 record transitions. See the
[upstream PAR2 reference](https://github.com/Parchive/par2cmdline/blob/master/man/par2.1).

| Category | Meaning and next action |
| --- | --- |
| `unrepairable` | Insufficient recovery blocks; restore from an independent copy. |
| `repairable` | PAR2 reports sufficient recovery data; use targeted repair. |
| `repair_failed` | Repair did not yield valid content; investigate or restore. |
| `missing_parity` | No usable baseline found; confirm healthy content before accepting it. |
| `invalid_parity` | Critical parity information is invalid or incomplete; recover parity or explicitly establish a new baseline. |
| `io_error` | Check mounts, permissions, and disk health, then retry. |
| `changed_during_scan` | Verification was inconclusive because the file or parity changed; stop writers and retry. |
| `changed_unverified` | A newer source timestamp or pending remediation needs verification; intent is unknown. |
| `missing_file` | Verification or the directory inventory found a protected file absent; its parity is retained. |
| `tool_error` | PAR2 could not complete normally; inspect its evidence. |

A timestamp cannot prove an intentional edit. Scheduled maintenance preserves
existing parity rather than replacing it when source timestamps advance.
Newer content that differs from parity requires an operator decision: repair
to the old baseline, restore an independent copy, or accept the new content.

## Recover or accept one file

```bash
basaltw scrub repair nas --file /srv/data/photo.jpg
basaltw scrub restore nas --file /srv/data/photo.jpg --from /mnt/backup/photo.jpg
basaltw scrub accept nas --file /srv/data/photo.jpg
```

Each command asks for confirmation; `--yes` supplies it explicitly for scripts.
There is no bulk accept, automatic deletion, or automatic acceptance of damaged
content.

`repair` copies the existing file and parity into a private workspace, runs
PAR2 repair there, then independently verifies the candidate. `restore` copies
the supplied backup into that workspace and verifies it against existing parity.
A rejected candidate leaves the live file intact. A successful candidate is
published through a temporary file beside the live file and an atomic replace.
Existing ownership, mode, and POSIX access ACL are retained when replacing a file.
Recovery checks available space for retained copies and publication before
staging. Repair and restore reject multiply hard-linked targets because replacing
one name would leave the other names pointing at the old contents; separate the
link deliberately before recovering it. Acceptance does not replace source data.

`repairable` is PAR2's estimate, not a successful repair. A repair can still fail
its staged reconstruction or independent verification. Failed candidates remain
in the recovery workspace; the live file and parity stay intact. The finding
retains the reviewed live file identity so a separately reviewed restoration can
proceed if that file has not changed. Otherwise verify the live file again first.

Staging retains the original file before changing the live copy. If reading
that original fails, repair, restore, and acceptance stop with an I/O error,
even when an independent backup is readable. For example, Btrfs checksum
rejection can make a damaged extent unreadable instead of returning its bytes.
These commands do not bypass that preservation requirement or provide raw-device
recovery. Keep the source and parity evidence, recover to a separate healthy
target using an independent copy, and verify that copy before an explicit
cutover. PAR2 repair of readable logical corruption does not establish recovery
of an unreadable filesystem block.

`accept` means **you have confirmed that the current content is the desired
baseline**. It builds and verifies new parity in staging before replacing the
active parity generation. It does not prove that the current content is historically
correct. It can also establish protection when parity is missing or invalid.
Absent and empty files cannot be accepted as PAR2 baselines. Restore and repair
require existing parity so a candidate cannot silently become a new baseline.

## Persistence, locking, and recovery copies

### Reviewed file disposition in the panel

The [Shares & Data triage controls](../services/shares-data.md#triage-selected-findings)
support batches of up to ten findings from one scrub task: verify, quarantine or
permanently delete. Exact paths and one action are reviewed and confirmed in the
panel. The local recovery service starts the worker after submission. Deletion
requires the displayed `DELETE N FILES` confirmation. Repair,
restore and acceptance stay individual operations.

Quarantine automatically verifies a selected file against existing parity when
its recorded identity is stale or absent, or its finding does not confirm
repairable or unrepairable damage. Healthy files stay in place and their
findings resolve. Stable files confirmed as repairable or unrepairable are moved
using their freshly verified identities. Missing files, missing or invalid parity,
I/O errors and other inconclusive checks are skipped with their new classification;
the remaining files continue. A file changing during verification or before the
move is never automatically retried. Inspect per-file outcomes in activity.
Permanent deletion still requires matching recorded identities; use **Verify
selected files**, wait for the next export and review deletion again if needed.

Each selected path is checked before its action. If a file cannot be processed,
activity identifies that file and the worker continues with the other reviewed
files. A quarantine recheck can resolve a healthy file even if its source
storage would prevent a move. Per-file results distinguish files kept healthy
from files moved into quarantine.

Quarantine retains corrupt bytes under the source root's private, root-owned
`.basaltwater-quarantine` directory. For files in a nested mount, bind mount or
Btrfs subvolume, quarantine lives at that boundary inside the scrub root, keeping
moves within the source mount and device. Mount boundaries come from Linux's
mount inventory; unavailable or invalid inventory stops disposition before moving
files. An operation directory preserves the source
relative path with a `.corrupt` suffix. If the suffix would exceed the filesystem's
filename limit, the operation directory stores `source.corrupt` and the report
retains the original path. The worker restores mode 0700 on a root-owned
quarantine directory with a valid root-owned marker and mode 0600 on the marker
itself. An empty, root-owned directory writable only by root can be initialized
when the marker is absent. Existing contents require a valid marker that other
users cannot write. The worker preserves older quarantined contents and their
permissions. Disposition requires
a regular file with one hard link on a writable filesystem and Linux
`renameat2` support. Deletion first moves the reviewed inode privately, rechecks
it, then unlinks it. An uncertain move or deletion retains a durable intent and
requires inspection rather than replay.

Read-only snapshots remain read-only. The panel reports read-only storage,
permission refusals, exhausted space/quota and cross-device moves separately.
It never changes mount or snapshot flags to force disposition.

Disposition rejects reserved scrub metadata, every configured parity database,
and files covered by more than one configured scrub task, including paused tasks.
Selecting one task does not override these safeguards: disposition updates only
one report. Verification remains available; coordinate recovery across overlapping
tasks through the administrator command line.

Disposition history remains in `findings.json`, independently of later finding
resolution. Original parity is retained. Missing disposed paths do not become
ordinary missing-file findings; reappearing bytes require fresh verification and
never silently establish a baseline. Quarantine is excluded from inventory and
mirror traversal. Existing mirror copies remain protected; releasing this
protection is not supported by these controls. Do not remove the scrub declaration
to bypass it. Inspect per-file worker results before individually reviewing any
remaining files after interruption.

The panel shows the latest worker result and recent requests. Large requests can
show a file count with a details link instead of repeating every path, keeping the
current request visible and cancellable before dispatch. A worker result too large
for the activity response is explicitly marked unavailable there; inspect its
retained record. Each new batch also retains a root-only
JSON record at
`/var/lib/basaltwater-privilege-broker/data-payload-JOB_ID.json.claimed`, containing
its reviewed parameters, per-file outcomes and quarantine destinations. Inspect
this record as an administrator when a newer job has replaced the panel result.
An unfinished record can still say `running` or `pending`; it is not a resumable
queue or proof of completion. Compare it with the worker and disposition report.
An empty claim can come from an older worker or interrupted initialization; it
does not establish whether effects occurred. Claims prevent replay even when
initialization fails; never remove them to retry a job. Records are retained
without automatic pruning and may contain private file paths.

Reports are stored at `DATABASE/.basaltwater-scrub/findings.json`. The metadata
directory name is reserved. Original files, original parity, staged candidates,
and an operation manifest are retained in private `recovery-*` directories
beside the report. The command result includes their location. These copies
consume additional space on the parity volume and are not automatically pruned.
Keep them until you have confirmed recovery and made an independent backup.
They are recovery evidence, not a replacement for an independent backup.

Commands share `/run/lock/storage-ops.lock` with scheduled storage work and
refuse to run while it is busy. Required configured mounts must be present.
Keep protected files and parity stable during recovery: ordinary concurrent
writes are checked, but these tools do not provide filesystem snapshots or
protection from a hostile writer racing path checks.
Recovery checks the live file again after publication. A change during that
publication leaves the finding open as `changed_during_scan` and records
`published_unverified` in the retained manifest; stop writers and use targeted
`verify` before treating the file as healthy.

Findings survive daily parity maintenance and setup reruns. A successful fast
maintenance pass does not resolve them. Inventory checks preserve parity for
all missing protected files and never delete retained recovery copies. Intentional
deletions therefore also require review; there is no automatic parity pruning.

New and accepted parity sets live in immutable generation directories under
`DATABASE/.basaltwater-scrub/sets/FILE_ID`. `FILE_ID` is derived from the relative
source path; PAR2 filenames inside each generation are independent of that source
name. One atomic `active.json` replacement selects the complete verified set.
Older generations and legacy parity are retained. Existing unambiguous legacy
sets remain readable without rewriting them; acceptance migrates that file to
the generation layout. Ambiguous legacy volume-like filenames fail closed and
require reviewing the old evidence and using a separately configured empty
database. New generation sets support `.par2` and volume-like source filenames.
Parity discovery requires a complete directory enumeration. An enumeration
error leaves existing parity untouched and records an `io_error`; only a missing
parent directory is treated as empty during an initial build. Matching parity
names must be regular files; directories, symlinks, and special entries fail
closed as invalid parity.

An interrupted switch leaves either the previous complete generation or the new
complete generation active. Its recovery manifest/finding can still be pending
if the process stopped after the switch; targeted `verify` checks the active set
and resolves a healthy file. Unpublished generation directories are ignored and
retained. Initial builds have a four-hour subprocess deadline, verify before
publication, and retain failed `build-*` staging directories for inspection.
No command silently discards a corrupt report or rebuilds parity for an already
flagged file whose parity is missing. Do not edit active-generation metadata by
hand or prune retained generations until recovery is confirmed.

Old log-only errors are not imported. The next scheduled scan, or a targeted
`verify`, creates findings. An absent report means no findings have been
recorded by this version, not that the data has been verified healthy.

`--json` is available on every command. Status and inspection return zero on
successful retrieval even when findings are open. Verification and remediation
return zero only for a healthy result, and one for unresolved findings or an
operational error. SSH transport errors retain the SSH exit code.

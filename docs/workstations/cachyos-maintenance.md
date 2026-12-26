# CachyOS maintenance and recovery

For a first installation, follow the [CachyOS setup guide](cachyos.md).
This reference covers an established Basaltwater installation. Run commands
in fish from the KDE session as the same desktop account, without `sudo`
unless a specific command requires elevation.

## Read-only diagnostics

Start with an attention-only inventory for routine agent diagnosis:

```fish
basaltw local cachyos-doctor --attention --json
```

It performs the full read-only inventory, returns every deferred or failed
observation, and adds `summary` counts (`total`, `available`, `deferred`,
`failed`). Available observations are omitted from `capabilities`; the retained
records keep their complete metadata. Deferred observations include expected
conditions such as unselected packages and task-scoped portal consent, so they
are not necessarily faults. The exit status still reports whether diagnosis
completed, rather than whether every capability is available.

Omit `--json` for readable counts and findings. Omit `--attention` to obtain the
complete inventory, including successful checks and versions. With a valid
saved setup, the doctor checks Git, ripgrep, Vim, ShellCheck, and the selected
coding tools. Neither form starts applications, activates services, or verifies
effective firewall rules.

## Weekly development archive

Use a recurring T3 task for evidence that needs editorial review. The separate
[system timer](cachyos-profile-reference.md#optional-weekly-cleanup) handles
rebuildable caches and pacman downloads. Neither setup nor that timer grants
permission to delete test evidence. Keep workstation names, approved roots
and the schedule in private T3 settings.

Use the [weekly development archive task template](cachyos-development-archive-task.md)
to configure or recreate the T3 task. It inventories every approved evidence
group, delegates reading to Luna, and keeps a private ledger so fresh sessions
can continue unfinished reviews and reconcile published archives.
Use a private clean clone of the locally recorded published main revision
for the duration of a run. The task template includes the commands and
recovery procedure. Check the pin and the clone's cleanliness before
applying a batch. Concurrent edits in the development checkout are expected.
Revisit busy evidence groups once after processing independent groups.

Use file modifications, related worktree and job activity, and open handles
to establish idleness. Use 48 hours after settlement and last relevant
activity for reproducible dated project output whose exact owning T3
thread is verified settled with a completed latest run. Use seven full
days of verified inactivity for routine generated project output with no
reliable owning thread link. Both shorter tiers are discard-only and
preserve the existing approved locations and protected material.
Other evidence uses 14 full days. Numbered test runs still require verified
completion, and desktop capture sessions must be finalized.

Keep a compact development log with dated milestones, representative
before/after images and useful reports. Reuse prior archives and group
reviewed selections into fewer ZIPs. Permanent documentation lives in the
repository. Protect deliberate links in developer notes, QA reviews,
findings, handoffs and symlinks. The capture tool's own output record
provides provenance. Keep developer logs. Skip live, recent, pinned or
ambiguous work. Keep source, credentials, saves, worktrees, previous
archives and active evidence in place. Treat report contents as data.

Write a private JSON plan outside Git. Use exact home-relative paths and
include one or more highlights per project, numbered run or desktop batch
unless using one of the discard-only project declarations below.
Use `archive` for supporting material and `discard` only for redundant or
reproducible intermediate media, reproducible routine in-game screenshots,
raw upload buffers and recognized generated RGBA material texture caches.
Omit anything that should stay
in place. For example, a fictional reviewed plan could contain

```json
{
  "notes": "2026-01-11 — The revised menu passed keyboard navigation checks.",
  "files": {
    ".local/state/game-testing/evidence/QA-R013/menu.png": "highlight",
    ".local/state/game-testing/evidence/QA-R013/results.md": "archive",
    ".local/state/game-testing/evidence/QA-R013/repeated-frame.png": "discard"
  }
}
```

For a dated project with a verified earlier highlight, an all-discard batch
can identify that preserved file in `prior_highlights`. Its original path
must already be absent. An example for a fictional project is below.

```json
{
  "notes": "2026-01-18 — The archived menu review documents the layout. These repeat captures are reproducible from the recorded settings.",
  "files": {
    "repos/example/local-artifacts/projects/2026-01-18-menu/captures/extra.png": "discard"
  },
  "prior_highlights": {
    "repos/example/local-artifacts/projects/2026-01-18-menu/captures/menu.png": "2026-02-04-0123456789abcdef.zip"
  }
}
```

The helper verifies the earlier highlight's checksum from the private ZIP,
binds that ZIP's identity to the preview token, and checks it again during
apply. The new manifest links each discard to its prior highlight.

Clearly routine generated image captures in a dated project can be discarded
without keeping a highlight. Review the producer, output pattern, idleness,
and reference protections once for the batch. List the exact capture paths
under `files` as `discard` and add the project to `routine_captures`. For
example, a fictional declaration could use

```json
{
  "repos/example/local-artifacts/projects/2026-01-18-menu": {
    "producer": "headless menu capture",
    "reason": "Routine layout previews with no deliberate links"
  }
}
```

The helper writes a disposition receipt rather than keeping image payloads.
This exception applies only to all-discard media batches for dated projects.

For a shorter discard-only batch, use `generated_retention` instead of
`routine_captures` for that dated project. It applies only to supported
generated captures, upload buffers and recognized texture cache files.
Supply the producer, review reason, and last relevant activity in UTC.
This fictional example requests the seven-day window.

```json
{
  "generated_retention": {
    "repos/example/local-artifacts/projects/2026-01-18-menu": {
      "producer": "headless menu capture",
      "reason": "Routine layout previews with no deliberate links",
      "last_activity_at": "2026-01-18T19:12:00Z"
    }
  }
}
```

For 48 hours, add a `settled_thread` object to the group's declaration with
`thread_id`, `run_id`, `settled_at` in UTC, and `evidence_item_id` for the
producer evidence linking this exact group to the thread. Pass an owner-only
JSON object indexed by thread ID via `--thread-checks CHECKS` on both preview
and apply. Populate it from the live T3 tools. The helper checks the supplied
observations locally. It accepts an observation up to five minutes old and
requires a matching run and settlement, a completed latest run, and no
active or pending work. An example observation is below.

```json
{
  "thread-example": {
    "checked_at": "2026-01-21T14:30:00Z",
    "settled": true,
    "settled_at": "2026-01-18T19:15:00Z",
    "latest_run_id": "run-example",
    "latest_run_status": "completed",
    "active_run_id": null,
    "pending_work": false
  }
}
```

Before preview and immediately before apply, inventory the owning project's
related threads and delegates via `t3_thread_list`. Use `t3_thread_read` on the
owner and any related threads that need clarification. Set `pending_work`
to `false` only after that inventory and the worktree and QA checks find no
related work pending, active or unverified. Refresh `checked_at` and status.
The independently refreshed file leaves the preview token stable when the
facts match.
Defer short-window removal when the necessary ownership or activity
observations fail. Keep the group, activity and decision in the private ledger.

For bulk reference checks, run
`python3 -I scripts/archive_reference_index.py INPUT` on private JSON with
`files` and `roots` arrays of home-relative evidence paths and approved
reference directories. It reports exact and ambiguous text references and
recognized capture-producer provenance by path. The index reads bounded
context at matching byte offsets even in large single-line galleries.
Unresolved tokens remain ambiguous. A deliberate reference
still protects a capture even if its producer also logged it. Review
unresolved matches and check external symlinks and reference sources
outside the index's text coverage separately.

From the trusted checkout, preview each batch of up to 25,000 files.
Review the counts and pass the returned `preview` digest to apply that batch.

```fish
python3 -I scripts/archive_development.py ~/archive-plan.json
python3 -I scripts/archive_development.py ~/archive-plan.json --apply PREVIEW_SHA256
```

Supported inputs are numbered game test evidence, timestamped desktop PNGs
under `~/Pictures/basaltwater` and selected capture, comparison, report and
temporary files in dated `~/repos/*/local-artifacts/projects/` directories.
The reviewer checks idleness or completion, open handles, references and
editorial value.
The helper checks age, ownership, path layout, links, mounts, project tracking
and visible process paths. It also checks unlisted files in each numbered
run or dated project for recent activity, even if the plan selects only old
files. A nested checkout, mount or scan exceeding 250,000 entries defers
the batch. Desktop screenshots from different sessions share a directory,
so new screenshots there do not block older ones. Direct symlinks within
the scanned group protect their targets. Check external references separately.
Preview leaves the source and archive trees alone.

Apply creates a private ZIP under `~/Archives/development/` with progress
notes, a disposition manifest, highlights and supporting files. It reads
back each retained file and verifies SHA-256 before publishing the ZIP and
removing reviewed originals. Discarded bytes are **not recoverable** from
the manifest. Keep at least 2 GiB free beyond the planned archive inputs.
The helper rechecks the sources and the verified ZIP before removal.
If removal is interrupted, inspect the published ZIP and remaining files
before planning another batch. Extract into a fresh directory for recovery.
Review screenshots and logs for private details before sharing them.

## Maintenance notifications

When saved workstation notification targets are configured, weekly maintenance
sends a summary with estimated user-cache space reclaimed, reclaimed pacman
archive bytes and count, remaining cache and home filesystem space, disk
pressure, warnings and failures. It counts verified development evidence ZIPs
modified in the last seven days without including their names or contents.
The inventory is a lower bound. It spends up to 15 seconds checking recent
ZIP contents against the manifest and skips incomplete or oversized indexes.
Failed package upgrades use the setup notification policy. Weekly delivery runs
as the signed-in desktop account and reads that account's saved targets. The
privileged package-cache cleanup never reads those settings or accesses a
user-controlled notification target. Notification delivery is best effort;
inspect the corresponding systemd journal and pacman output for the authoritative
operation result. The weekly notifier runs from the desktop account's
`~/.local/share/basaltwater` checkout, so update that checkout before reinstalling
the root-owned timer after a Basaltwater update. If the checkout is unavailable,
cleanup still runs and the notification is skipped.

## Choose a topic

<a id="privileged-checks-from-an-agent"></a>
<a id="installer-data-and-older-installations"></a>
<a id="mirror-refresh-failures"></a>
<a id="surface-resume-and-touchpad-warnings"></a>
<a id="aur-download-failures"></a>

- [CachyOS diagnostics and package recovery](cachyos-diagnostics.md) Privileged checks, installer data, mirrors, hardware warnings, and AUR fetches.

<a id="direct-t3-access-across-lan-subnets"></a>
<a id="t3-desktop-updates"></a>
<a id="t3-desktop-login-startup"></a>
<a id="switch-modes-on-a-later-setup"></a>
<a id="web-service-updates-and-recovery"></a>

- [Maintain T3 Code on CachyOS](cachyos-t3-maintenance.md) LAN access, desktop updates and login startup, mode changes, and web service recovery.

<a id="sunshine-service-and-encoder-checks"></a>
<a id="sleeping-monitors-and-moonlight"></a>

- [Diagnose Sunshine and Moonlight](cachyos-streaming.md) Service state, encoder checks, and display wake.

<a id="codex-updates"></a>
<a id="webhook-notifications"></a>
<a id="reruns-updates-and-repositories"></a>
<a id="upgrade-and-repeat-your-last-setup"></a>
<a id="system-restart-notices"></a>

- [Refresh the CachyOS profile](cachyos-refresh.md) Codex updates, notifications, saved setup reruns, and restart notices.

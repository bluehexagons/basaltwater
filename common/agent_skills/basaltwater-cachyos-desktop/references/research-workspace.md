# Test a behavior from a local research folder

Start in a plain directory or Git worktree with a question about a game or
application. Keep local instructions, findings, case IDs and report style
there. An installed application needs no source checkout. Keep private run
records and images in a separate location outside Git.

For several subjects or multiple instruction files, use a
[research map and private store](research-map.md) to pin a selection and
find an existing attempt by ID.

## Write the brief

A single Markdown file such as `PLAN.md` is enough. Adapt this example.

```markdown
# Export dialog

- Question. Does the saved dialog show the selected image width?
- Scope. Review the supplied screenshot offline. No application input.
- Expected. The width field shows 800 px.
- Evidence. Keep the field and its label together. Record the observed
  value, any uncertainty and which image supports the finding.
- Stop. Finish after review or record why the image is insufficient.
```

Add build, account, permitted actions, attempt limits, timing, assistance,
recovery and cleanup when relevant. A brief records the plan. It grants no
desktop access or permission to share evidence. For a live task, check
[session and control](native-control.md) separately.

## Preserve the selected revision

For a run that needs a clock or handoff, read the selected brief with
`basaltw desktop instructions ./PLAN.md --json`. Follow any `next_argv`
pages. Use its SHA-256 in place of `DIGEST` below. The example assumes
an existing private directory `/absolute/private` owned by you with mode
0700, new output paths and a saved PNG. Substitute actual paths throughout.

```fish
basaltw desktop evidence run start --run-id export --attempt-id check-1 \
  --phase review --brief ./PLAN.md --brief-sha256 DIGEST \
  --output /absolute/private/review --json
basaltw desktop evidence run show /absolute/private/review/run.json --json
```

`--brief` snapshots one selected UTF-8 file up to 1 MiB as private
`brief.md` beside `run.json`. Supplying `--brief-sha256` rejects edits
between review and start. The command reads no other workspace instructions,
runs no local code and leaves the workspace unchanged. Use regular files and
canonical paths without symlinks. The ledger keeps the original `match_id`
field for compatibility. Use either `--attempt-id` or `--match-id` at start.
Both names refer to the same attempt in summaries.

Check `brief.state` when reopening a run. A verified copy matches the saved
bytes. A missing, unsafe or changed copy reports `unavailable` or `mismatched`
while keeping the original clock readable. An absent `brief` field means
no snapshot was recorded. Resolve any gap against the original instructions
before resuming. New instructions can change scope. Record the change and
its source without overwriting the old brief.

## Check a saved image

Choose the rectangle in source pixels after inspecting the PNG. Crop
creation uses FFmpeg. Offline verification can also run on its own.

```fish
basaltw desktop evidence crop /absolute/private/dialog.png --rectangle 20 30 240 80 \
  --caption "Export width field" --output /absolute/private/field --json
basaltw desktop evidence verify-crop /absolute/private/field/manifest.json --json
```

Select 1–32 version 1 literal-crop manifests. The verifier reads fixed
siblings `source.png` and `crop.png`, checks SHA-256 and declared byte
counts, then compares dimensions and every channel in the exact rectangle.
Use static noninterlaced 8-bit RGB or RGBA PNGs of the same type, up to
128 MiB each, 16384 pixels per side and 32 × 1024 × 1024 pixels. The
optional `visuals` extra accelerates filtered images. A derivative-only
export lacks the original needed for this comparison.

A local `source-receipt.json` is optional. When present its `parent_sha256`,
`sha256`, `geometry` and `geometry_px` must agree with the manifest's source
hash, crop hash, source dimensions and rectangle. Use
`--require-source-receipt` for collections that always have this file.
Neither JSON input may exceed 64 KiB. Paths inside records are never opened.

Inspect `results` in argument order by zero-based `index`. Each row separates
`manifest`, `source`, `derivative`, `pixels` and `source_receipt`. Missing
optional receipts stay `absent`. A conflict, unreadable record or failed
image check gives exit 2 with the other rows preserved. Use the returned
record digests to bind local ID, caption and link checks to the same bytes.
Verify the scene, claim, privacy and sharing permission separately.

## Check input between two screenshots

To investigate an apparent automatic change, keep the successful capture
receipts and original PNGs from one native recording. Finish and finalize
the segment. Verify the whole recording separately. Then check the interval
from the first frame receipt to the last in the original journal.

```fish
basaltw desktop evidence window /absolute/private/RECORDING.json \
  /absolute/private/before/capture.json /absolute/private/after/capture.json \
  --expect-no-input --json
```

- Exit 0 with `no_recorded_input: true` means the helper recorded no input
  between the selected frames. Physical input and the cause of the change
  remain open questions.
- Exit 1 with `issue: intervening_input` preserves the measured interval
  and lists the input kinds and times. Omit `--expect-no-input` to measure
  either case with exit 0.
- Exit 2 means the evidence cannot establish the interval. Resolve missing
  or inconsistent records before drawing conclusions.

Use a finished version 1 Linux boot recording of up to 8 MiB and 500
serial screenshot and input events. Each receipt may be up to 1 MiB.
Use canonical paths without symlinks. Relative arguments start in the
current directory. The check requires the private original recording at
its recorded path, ordered completed events throughout the segment, a
stable control revision and matching saved image hashes within the window.
`receipt_sha256` identifies the exact JSON inputs without including paths.

If an original PNG is missing, add `--retained 12 /absolute/private/copy.png`
for zero-based screenshot event 12. Repeat for other selected events.
Originals take precedence. A changed or unsafe file fails the check.
`retained_events` lists copies actually used. This does not repair the
recording or change whole-recording verification.

To time every frame from the last completed input before the window, add
`--from-input /absolute/private/input.json`. A process wait that timed out
after delivery is marked separately. If the reply is lost, use
`--from-input-event 11` with that input's journal index instead. The event
must be in this segment and match the first frame's input history. A
journal alone leaves the process wait outcome unknown. Neither option
changes the window or authorizes replay. Check the application effect,
process identity and current controller separately.

For delays between successive actions, [time linked inputs](action-timing.md)
from their saved native receipts or a local controller's records.

## Recover an interrupted attempt

Keep one controller. Hold input while reconciling worker state, ownership,
the latest intent and its effect. A provider error alone cannot establish
that a worker stopped. Compare the orchestration result, current lease if
used, application or job identity, recording and private ledger. Preserve
the attempt, original clock and limits. If needed, [locate the ledger by
ID](research-map.md#start-or-find-a-specific-attempt).

Use `desktop evidence run show RUN.json --json` to inspect the current
event count, latest checkpoint and context. For an ordinary context change
use `run context RUN.json --context ID --expect-events COUNT` and link any
saved records with repeated `--artifact PATH`. On a lost reply or conflict,
reread the ledger before attempting another update.

For a reported interruption, keep the worker's checkpoint and last durable
input receipt as immutable private JSON files outside Git. Record the
newest unresolved intent separately. Substitute the actual event count,
state and filenames below. Omit references you do not have.

```fish
basaltw desktop evidence run context /absolute/private/review/run.json \
  --context recovery --expect-events 3 --worker-failure interrupted unknown unknown \
  --worker-checkpoint /absolute/private/checkpoint.json \
  --last-action /absolute/private/action.json --artifact /absolute/private/intent.json --json
basaltw desktop evidence run show /absolute/private/review/run.json \
  --check-recovery --pending-input-id INPUT_ID --json
```

The three failure values are category, worker state (`stopped`, `running`,
`unknown`) and delivery (`not-sent`, `completed`, `partial`, `unknown`).
Use `stopped` only with independent confirmation. A returned earlier click
can coexist with an unknown later dispatch. Keep delivery unknown for an
action whose reply is missing.

Use `--check-recovery` only on a trusted ledger. It rereads the two
pinned files from the latest reported interruption and verifies their
SHA-256. Ordinary artifact links are outside this check. Missing or
changed pins give exit 2 with the original clock and history still
readable. `not_pinned` means the record was never attached. Omit
`--pending-input-id` when the intended ID is unknown. Otherwise compare
the exact intended input ID to the last verified receipt. Inspect
`recovery_check.pending_input_match` even on success. A different ID leaves
the later action unresolved. A match identifies the receipt only. Inspect
its delivery, the reported failure and application effect separately.

Before acting, confirm the previous controller has released the desktop,
check [current control](native-control.md) and inspect a fresh observation.
Honor disabled control and human override. Resolve any pending effect before
retrying. Keep elapsed time across interruptions. Resume cleanup at the
first unverified step if the task already ended.

## Close the review

Use the actual run artifact returned by start. After inspecting the image,
link the selected manifest and keep the interpretation in your own notes.

```fish
basaltw desktop evidence run checkpoint /absolute/private/review/run.json \
  --artifact /absolute/private/field/manifest.json --note "Width field inspected" --json
basaltw desktop evidence run finish /absolute/private/review/run.json --json
basaltw desktop evidence run show /absolute/private/review/run.json --json
```

Check `finished` and the saved brief status. Checkpoints link files by path.
Recheck retained evidence before citing it. A finished ledger alone cannot
establish an outcome, recorder finalization or application exit.

For a handoff, [prepare a private report](research-report.md) from reviewed
claims and literal crops. Check differences against the actual previous
handoff before deciding what merits another report.

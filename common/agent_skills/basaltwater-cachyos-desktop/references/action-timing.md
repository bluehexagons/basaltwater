# Time linked actions offline

Use this after a [research session](research-workspace.md). Work with
trusted, closed records in private storage. These checks read paths named by
the receipts. Keep original files in place. Use `--same-boot` only after
confirming all selected actions, frames and viewer brackets share a Linux
boot and monotonic clock. The flag records your assertion.

## Start with native input receipts

Save the full JSON from a successful native input with a follow-up
observation and from the next completed input based on that observation.
Keep the original screenshot and any preview. Make a private index such as
`pairs.json` next to the receipts. No project scripts or repository are
required.

```json
{
  "samples": [
    {"id": "select-to-save", "first_input": "select.json", "next_input": "save.json"}
  ]
}
```

```fish
basaltw desktop evidence timing ./pairs.json --same-boot --json
```

The four intervals in milliseconds cover dispatch to completion, completion
to frame receipt, dispatch to frame receipt and frame receipt to the next
dispatch. Verify the actual application effect separately. For a claim about
the absence of helper input, use [the recording](research-workspace.md#check-input-between-two-screenshots).

Use distinct IDs of up to 128 ASCII letters, digits, dots, underscores or
hyphens, starting with a letter or digit. A selection can contain 1–4096
samples. Each JSON file can be up to 1 MiB. Relative references start in
the directory of the declaring file. Use canonical paths without symlinks
or parent components. Images must be owned private regular files.
Keep the returned `index_sha256` with the private report. An invalid
sample gives exit 2 and no timing table. Inspect the numbered row and
record exclusions before making a new selection.

## Include controller stages

A local controller can supply full runner records to separate artifact
preparation, working views and mapping from other delays. Replace an
index row with one like this.

```json
{"id": "pair-1", "first": "move-a/runner.json", "next": "click-b/runner.json", "viewer": "view.json"}
```

Each runner names its native input in `receipt`, passive point mapping in
`map` and follow-up capture in `capture_receipt`. Keep completed delivery,
dispatch and frame ticks, preview, input timing, controller preview-ready
time and map CLI start. Preserve the input's nested observation and last
input identity. See the [fixture](https://github.com/bluehexagons/basaltwater/blob/main/tests/test_desktop_action_timing.py)
for the field names. The check reconciles those receipts, verifies the
first source and preview SHA-256, and requires the next mapping and input
to use that observation.

Omit `viewer` unless a successful view call was measured. Give the receipt
a `source_action` path to the first runner, `view` path to the inspected
file, whole `viewer_elapsed_ms`, and `bracket_before_monotonic_ns` and
`bracket_after_monotonic_ns` as integers or decimal strings. Use `crop`
of null for the full preview or working JPEG. For a retained crop supply
`[x, y, width, height]` in preview pixels. The check verifies crop bounds
and file presence. Verify the pixels and legibility separately.

For a directory containing direct `click-*`, `move-*` and `drag-*` steps,
use automatic selection. Each step has sibling `runner.json`, `map.json`,
`input.json` and `capture.json`. Keep the output outside the session.

```fish
basaltw desktop evidence timing /absolute/private/session --session --same-boot --json
```

The check orders up to 4096 steps by frame receipt time. A `frame-*`,
`key-*` or `pad-*` observation breaks the sequence. A proven mapping
expiry before dispatch also breaks it, using the failed command's return
time. See `expired_maps` and `unlinked_neighbors`. Zero linked pairs means
no coverage. For an incomplete directory use an explicit reviewed index.
Elapsed gaps may include waiting, decisions and tool calls. Keep the
cause unknown without independent measurements.

## Repeat after cleanup

- Add `--use-retained` to check missing PNGs against `retained-source.png`
  and `retained-preview.png` beside the capture receipt or direct input.
  Keep original viewer paths. See `retained_pngs` for copies actually used.
- Add `--recheck-pruned` to reproduce a missing sibling `relay.jpg` in
  memory with the optional `visuals` extra. A matching opaque preview,
  recorded JPEG quality and subsampling, exact size and SHA-256 are
  required. See `jpeg_reproduced`. An encoder change may prevent recovery.

Neither option replaces present files or modifies an archive. Preserve the
initial report and document any evidence loss.

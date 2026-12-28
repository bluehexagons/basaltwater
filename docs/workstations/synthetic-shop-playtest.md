# Reproduce a synthetic shop scene

Use a disposable [recorded playtest profile](cachyos-development-session.md#launch-a-recorded-playtest-profile)
to test a rare case without playing through the preceding turns. This worked
example uses Basaltwater's [Qt fixture](../../scripts/conditional_fixture.py)
and a synthetic shop. The target starts with five coins and no relics. One
purchase should leave two coins and one relic in the task's save data.

## Prepare and launch

Use a private disk-backed directory outside Git. Set `BASE` to the Basaltwater
checkout containing the fixture. The launch uses an existing system Python
with PySide6.

```bash
umask 077
BASE=/absolute/basaltwater
RUN="$HOME/.local/state/basaltwater/shop-rehearsal"
mkdir "$RUN"
PROJECT="$RUN/fixture-project"
mkdir -p "$PROJECT/fixtures"
printf '%s\n' '{"scene":"shop","serial":1}' > "$PROJECT/fixtures/shop.json"
jq -n --arg script "$BASE/scripts/conditional_fixture.py" '{
  version: 1,
  playtests: {"synthetic-shop": {
    argv: ["/usr/bin/python3", $script, "--playtest-profile", "--seconds", "600"],
    seed: {"data/basaltwater-fixture/control.json":"fixtures/shop.json"}
  }}
}' > "$PROJECT/basaltwater-agent.json"
```

Check `/usr/bin/python3 -c 'import PySide6'` and the running helper's
`recorded-playtest` capability. Run these commands with existing owner-approved
desktop control and no unrelated recorder active:

```bash
basaltw desktop --native develop playtest synthetic-shop --project "$PROJECT" --dry-run --json
basaltw desktop --native evidence start --project "$PROJECT" --json > "$RUN/recording.json"
basaltw desktop --native develop playtest synthetic-shop --project "$PROJECT" --json > "$RUN/launch.json"
TASK=$(jq -er '.job.id' "$RUN/launch.json")
basaltw desktop --native develop status "$TASK" --json > "$RUN/task.json"
PROFILE=$(jq -er '.profile' "$RUN/task.json")
SAVE="$PROFILE/data/basaltwater-fixture/state.json"
```

If launch is unverified, reconcile the same task with `develop list` and
`develop status`. Once the window is visible, verify that `state.json` is
under the returned profile and its `scene`, `serial`, `coins` and `inventory`
are `shop`, `1`, `5` and `0`. The profile contains a copy of the seed.
The source file `fixtures/shop.json` should retain its original bytes. A real
game may require explicit save-path flags. Verify its observed write location
on one disposable run before testing with the game.

## Capture, test and close

```bash
cp "$SAVE" "$RUN/state-before.json"
basaltw desktop --native screenshot --compact --preview-width 1000 --json > "$RUN/frame-before.json"
```

Inspect the starting image. If the test requires an observable focus check,
first click the center of the large colored square on the left of the
unobscured fixture, clear of **Buy relic (3)**. Verify one press and one
release, five coins, no relics and no purchase in the view and save.
The fixture gives no hover feedback. A delivered pointer move alone
cannot establish focus. Keep the same focus check in both timing cohorts.

Map **Buy relic (3)** using the latest inspected capture receipt
and verified image dimensions. Send the single mapped click with
`--observe --preview-width 1000` and save its complete JSON response as
`"$RUN/action.json"`. Use the [capture-to-input workflow](desktop-observations.md#capture-and-bind-one-action).
Inspect the follow-up image, then copy `"$SAVE"` to `"$RUN/state-after.json"`.
Check that the view shows two coins and one relic, the save shows `coins: 2`
and `inventory: 1`, and the fixture logged one `purchase`. The input receipt
records delivery. The image and save establish the effect separately. If the
follow-up cannot be inspected, take a new capture before considering further input.

The fixture accepts a cooperative Quit command in its private profile. Replace
its control file atomically so the application sees one complete instruction:

```bash
CONTROL="$PROFILE/data/basaltwater-fixture/control.json"
printf '%s\n' '{"quit":true}' > "$CONTROL.new"
mv "$CONTROL.new" "$CONTROL"
basaltw desktop --native develop wait "$TASK" --timeout 15 --json > "$RUN/exit.json"
basaltw desktop --native evidence finish --task "$TASK" --json > "$RUN/finish.json"
basaltw desktop --native evidence verify "$(jq -er '.artifact' "$RUN/finish.json")" --json
```

Check that the named task completed and appears in the finish reply.
If `task_inventory_truncated` is true, inspect the following fields.

- `task_inventory_scan_truncated` means the scan reached its directory limit.
- `task_inventory_matches_truncated` means discovery found more than 50 matches.
- `task_inventory_selection_truncated` means combining discovered and explicitly
  attached or previously recorded tasks exceeded the 50 snapshots available.
- `task_inventory_records_skipped` counts unreadable or invalid task records.

Any of these limits leaves the inventory incomplete. Check named task IDs
directly. Use `events_truncated` and the separate capture verification for
recording coverage.

A second test uses a new run directory and a fresh task. Compare its starting
state to the first baseline and verify that the two task profiles have different
paths. Keep the original seed and capture receipts with the private run notes.

## Compare the next input across controller histories

For a timing trial, use the same recorder and fresh profile procedure above.
Before launch, assign a sample ID and choose a neutral move inside the fixture
away from its controls. Fix the controller model, effort, viewer, monitor,
window placement, preview width, crop and settling delay across trials. Record
the invoked CLI and fixture checkout separately from the resident helper's
`worker_provenance` and the controller host. The December baseline used
2256 × 1504, a 1050 × 700 preview, a 403 × 226 crop and 500 ms settling.

1. Inspect the starting view. Buy once with `--observe`, `--preview-width 1050`
   and `--settle-ms 500`. Deliver the compact result and image together, retaining
   the full result privately. Check the save and inspect the purchase crop.
2. In the very next exchange, map the neutral point from **that purchase
   capture receipt** and move once with the same observation flags. Add the
   crop origin when using preview coordinates. Never reuse another trial's
   target without inspecting the current layout. Keep interruptions and
   refusals separate from successful pairs.
3. Check one additional press, one additional release and one purchase
   relative to the pre-purchase counts, then quit and verify as above.
   Repeat three times in a fresh context and three times after extended
   work. Record intervening tasks, elapsed time and history size if available.
   Label a compacted context as recovery. A fresh controller later in the
   session helps check for elapsed-time effects.

Join the purchase map and dispatch by observation ID. The purchase's **new**
observation ID must match both the move map and move dispatch. Verify the
capture and preview SHA-256 values and PNG dimensions against the paired
receipt. On one Linux boot, report each interval and its cohort median from
dispatch through frame receipt, capture result readiness, runner preview
readiness, next map start and next dispatch. See the
[receipt timing fields](playtest-preparation.md#measure-a-fixed-input-and-preview).
Runner readiness precedes serialization and return to the host.

Privately link each pair to its host tool call IDs. Ask the host for tool
completion, image attachment and following provider request timestamps.
Compare times only within a common clock. Keep missing stages unknown and
report the entire runner-to-map interval even when host spans overlap it.
For an identified bottleneck, change one variable and repeat. Require a
median frame-to-next-dispatch reduction of at least one second that also
exceeds the larger within-cohort range. Treat noisy results as inconclusive.

See the [December fixture measurements](../testing/paired-shop-timing.md)
for an example with separate host and native clocks.

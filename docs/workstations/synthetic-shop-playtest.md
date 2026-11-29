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

Inspect the starting image. Map **Buy relic (3)** using the paired receipt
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

A second test uses a new run directory and a fresh task. Compare its starting
state to the first baseline and verify that the two task profiles have different
paths. Keep the original seed and capture receipts with the private run notes.

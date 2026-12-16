# Prepare a small controller packet

Use this worked path with the game's required procedures and the installed
desktop skill. The coordinator selects applicable inputs before dispatch;
the controller completes required reading and live qualification before play.
This recipe uses existing tools and grants no desktop permission. See
[game testing](game-testing.md) for clocks, scope and normal cleanup.

## Bound the reading before launch

Give the controller one deliverable, explicit repository roots, exact required
files, model/effort/service, one desktop owner, setup/play/reporting allowances
and a private return destination. Keep optional references separate from required
reading. Follow a reference when its operation is needed or its instructions
require it; a link alone is not a request to recursively read a documentation
tree. Do not replace mandatory instructions with an informal summary.

Start setup accounting before the first read. If the required reading will not
fit the allowance, narrow the assignment before launching. A truncated response
calls for the missing range, not a new launch or abandonment of an otherwise
usable control route. Retain setup failures separately from gameplay starts.

For a fictional Linux run, create a new private directory under an existing
private parent. Do not reuse an earlier run's filenames:

```bash
umask 077
PLAYTEST_EVIDENCE=/absolute/private/new-run
mkdir "$PLAYTEST_EVIDENCE"
mkdir "$PLAYTEST_EVIDENCE/reads"
basaltw desktop --native preflight --repository /absolute/game \
  --instruction /absolute/game/AGENTS.md \
  --instruction /absolute/skills/desktop/SKILL.md \
  --output "$PLAYTEST_EVIDENCE/preflight" --json \
  > "$PLAYTEST_EVIDENCE/preflight-response.json"
```

Inspect its individual checks. Add every other required file to this selection
(at most 16 per preflight). Preflight emits metadata, not the instruction text.
Keep additional preflight manifests if the assignment requires more files.
Omit `--native` for Debian; qualify its actual backend independently.

Native preflight samples `checks.display_power` independently of the helper,
including when it is stopped. The sample covers outputs reported by KDE. If
the display is asleep and `checks.human_control.value` is `enabled`, use
`basaltw desktop --native wake`. Start the helper if needed, then inspect a
fresh capture before input. If the power check is unavailable, inspect the
local KDE session. [Sleeping displays](../../common/agent_skills/basaltwater-cachyos-desktop/references/native-control.md#sleeping-displays)

Start with one page per reply. `desktop instructions` returns at most 4000
Unicode characters per call. Batch pages once their combined output fits the
outer tool's measured budget. End each displayed body with its page number,
half-open range and character count. Acknowledge only bodies whose end markers
arrived:

```bash
basaltw desktop instructions /absolute/game/AGENTS.md --characters 2000 --json \
  > "$PLAYTEST_EVIDENCE/reads/001.json"
cat "$PLAYTEST_EVIDENCE/reads/001.json"
```

After reading that page, record its receipt path, digest and exact half-open
Unicode range in the caller-owned acknowledgment ledger. Continue from its
returned `next_argv`, which carries the digest and chosen page size. The
equivalent explicit command is:

```bash
basaltw desktop instructions /absolute/game/AGENTS.md \
  --start RETURNED_END --characters 2000 --sha256 RETURNED_DIGEST --json \
  > "$PLAYTEST_EVIDENCE/reads/002.json"
cat "$PLAYTEST_EVIDENCE/reads/002.json"
```

Do not run a loop that prints every page into one large reply. A response's
`unread_ranges` covers only that response: after reading pages `[0,2000)` and
`[2000,4000)`, the cumulative coverage is `[0,4000)`, even though the second
response lists the earlier range as unread. Merge acknowledged ranges per
path/digest, counting overlaps once. Changed digests require a new manifest and
review; preserve the earlier history. Saved bytes or an acknowledgment do not
prove delivery through a truncating outer tool or model comprehension. See
[evaluation receipts](desktop-evaluation.md#compact-read-only-preflight).

## Rehearse a small visual observation

For a host with a local image reader (for example Codex `view_image` or
Claude Code's Read tool), resolve the named image and receipt from the saved
result:

```sh
basaltw desktop evidence records view /private/run/frame-result.json --json
```

Open the returned `screenshot_preview` by path in the controller context.
The same reply identifies its `capture_receipt`, exact PNG dimensions, and
freshness as saved at capture time. If the viewer refuses it, retain the
reported refusal and generate a smaller view from the same saved capture:

```sh
basaltw desktop evidence records view /private/run/frame-result.json \
  --presentation refused --preview-width 800 --json
```

Keep the saved result, original PNG and both mapping receipts. Open the new
preview with its newly returned receipt. The resizer verifies the original
PNG hash and preserves the existing observation ID and age. Use the same
`--preview-width` option on a result with `stage: capture_preview` if it
retained the original PNG and its matching receipt. If live
`map-point` returns `next_step: capture_and_inspect`, take a new screenshot,
inspect it for the intended target, then map with the new receipt. Use a
[reviewed crop-only export](native-qa-evidence.md#literal-crops-and-reviewed-portable-reports)
when a finding needs a progress attachment.

Before play, take and inspect one context image using the session's image viewer.
Save the JSON receipt and returned PNG path; do not print PNG/base64 data as text.
Check how large images are presented and whether the viewer has a response or
session image limit. Prefer a readable crop for later local decisions when the
surrounding scene is already understood. Retain enough context to confirm focus,
scene and target; periodically refresh context after changes.

On native CachyOS, choose a rectangle from the inspected full-monitor image:

```bash
basaltw desktop --native screenshot --crop X Y WIDTH HEIGHT \
  --next-frame --compact > "$PLAYTEST_EVIDENCE/crop-observation.json"
```

Open its returned PNG. The receipt retains full monitor `geometry`, PNG
`image_geometry` and `image_origin`. Use `map-point --capture` with the actual
presented dimensions; never reuse full-image coordinates on a crop. Offline
`evidence crop` can prepare a literal evidence derivative but cannot refresh an
observation or authorize input. Keep original images, receipts and crop provenance.
See [observation mapping](desktop-observations.md) and
[literal evidence crops](native-qa-evidence.md).

For a repeatable source-driven example, use the
[synthetic shop playtest](synthetic-shop-playtest.md). It seeds a new profile,
observes where the fixture writes its save, and checks one purchase with both
images and saved state.

Keep the complete mapper or input result when an action fails. A mapping
refusal with `effect: none` permits a fresh capture and a new mapping based
on the current view. In a saved sequence reply, inspect the top-level
`effect`, the completed count, and the nested `failed_action` separately.
For example, earlier actions can make the sequence's effect `partial`
while the failed step reports `input_delivery: not-sent`. Use the
`full_result` artifact to recover earlier action receipts and complete
diagnostics before deciding how to continue.

If the viewer refuses more images, preserve the failed presentation and try a
supported smaller view only when the viewer still accepts it. A smaller PNG
cannot guarantee recovery from a cumulative image limit. OCR may support a text
claim, but cannot replace visual inspection of layout, focus or pointer targets.
If no qualified visual route remains, stop dependent input and report the gap;
do not widen freshness limits or blindly replay an action.

### Pair the verified preview with the result

If the controller can return an image and metadata together, do the capture,
receipt verification and local viewing in one tool exchange. This removes a
model request that would only select the viewer. Keep the next input in a
separate decision after inspection. Runners that already verify and pair
their images can keep that route.

For Codex hosts exposing `functions.exec` with `jq` installed, use this
JavaScript in one call.
Set `workdir` to a new private directory outside Git. Choose a qualified
monitor or add a native crop for the intended area. To observe an authorized
action, substitute the already mapped `input ... --observe --preview-width
1050 --json` command for the screenshot line. Preserve the redirect. The
full result stays in the directory even if verification or viewing fails.

```js
store("currentView", null)
const result = await tools.exec_command({
  workdir: "/absolute/private/new-trial",
  cmd: `set -euC
umask 077
basaltw desktop --native screenshot --compact --next-frame --preview-width 1050 --json > result.json
basaltw desktop evidence records view "$PWD/result.json" --json > view.json
jq --slurpfile view view.json '{delivery: .input_delivery, view: $view[0]}' result.json`,
  yield_time_ms: 30000
})
if (result.session_id != null) {
  text({pending: result.session_id})
} else if (result.exit_code !== 0) {
  text("Inspect result.json before continuing. Do not repeat the action.")
} else {
  const {delivery, view} = JSON.parse(result.output)
  const pathFor = kind => view.artifacts.find(item => item.kind === kind)?.path
  const receipt = pathFor("capture_receipt")
  const path = pathFor("screenshot_preview")
  if (!view.ok || !receipt || !path) throw Error("Incomplete preview")
  text({delivery, observation: view.observation_id, geometry: view.geometry})
  try {
    image((await tools.view_image({path})).image_url)
    store("currentView", view)
  } catch {
    text("Presentation failed. Keep the saved result and pause input.")
  }
}
```

If pending, finish the same session with `tools.write_stdin` and process
its completed output. A screenshot normally has null delivery. For observed
input require `completed` before continuing. If delivery is missing or
uncertain, inspect the saved result and stay idle. A stored view establishes
only local verification.
Check that the image arrived, inspect the effect and confirm its displayed
size before mapping. Recover the private receipt from the `capture_receipt`
artifact in `load("currentView")`. If a runner retained a copy, compare its
bytes and observation ID with the verified receipt. Filenames can differ.
On refusal, follow the smaller-view procedure above without replaying input.

### Measure a fixed input and preview

Use the [disposable observation probe](short-observation-sequences.md#disposable-native-qualification)
to compare preview timing in a short controller context and after a long working
context. Start a fresh probe for each sample. Keep the monitor, controller route,
preview width, settling delay and viewer fixed. Inspect a fresh capture, map
**Advance**, and dispatch it once with `input --observe --preview-width WIDTH`.
Keep both the input result and the preview it names. Stop if delivery or
capture is uncertain.

For a paired purchase and predetermined follow-up, use the
[synthetic shop timing trial](synthetic-shop-playtest.md#compare-the-next-input-across-controller-histories).

On Linux, the result's `timing` breaks out the capture request round trip
(`capture_round_trip_ms`), preview generation including the image copy and
hashes (`preview_render_ms`), and capture artifact handling including the mapping
receipt (`capture_artifacts_ms`). `capture_result_ready_monotonic_ns` timestamps
the end of artifact handling before the CLI serializes its reply. These fields
also apply to a standalone `screenshot`, where there is no preceding input.
Completed measurements can accompany a partial or failed result.

In the controller, time receipt of the command result, then time the actual
image-viewer call from invocation through its returned image or refusal. Use a
monotonic clock for the controller durations. On the same Linux boot and clock,
compare the CLI ready timestamp with the helper's
`observation.frame_received_monotonic_ns` when available. Keep any later
time before another input separate, and identify known waits or decisions.
When the viewer or controller lacks a comparable clock, record its measured
duration separately. The CLI has no visibility into the viewer or the
controller's interpretation of the returned image.

## Return facts before prose

### Transfer a shared screen between local players

For an updated Linux helper and gamepad bridge, use the
[desktop team lease](desktop-teams.md#claim-hand-off-and-recover-input) to
enforce ownership. Keep the run ledger for match context and clocks. The
standalone ledger route below is available for existing tool versions and
recorded cooperative handoffs.

Use one private run ledger for both seats. The coordinator names the first
owner. Only the named owner captures or operates devices. At a safe boundary,
finish the action, check delivery and the observed effect, neutralize controls
and stop input. Read `evidence run show` and inspect `last_context.context`,
`finished` and `events`. Transfer using that exact event count:

```sh
basaltw desktop evidence run context /private/match/run.json --context seat-two \
  --expect-events 12 --note 'Round 3, seat one ready, controls released' \
  --artifact /private/match/last-input.json --json
```

The count check and append share the ledger lock. On conflict or lost reply,
inspect the ledger before taking another action. `last_context` survives
ordinary checkpoints. The recipient verifies the named seat, current desktop
permission, fresh frame, device mapping and phase. This is coordination between
cooperating players. The desktop supervisor still enforces human control.

For routine compaction, use the same `run context` form with the new context ID
and attach any checkpoint or input receipt with repeatable `--artifact PATH`.
This appends one event and leaves `last_recovery` unchanged. Reserve
`--worker-checkpoint` and `--last-action` for a reported `--worker-failure`.
Save each command reply under a new name, including a rejected first attempt
and its corrected retry.

Before a consequential action, leave a private dispatch intent and checkpoint
at a path the coordinator can read. Save the input reply to a new file before
moving on. During settings restoration, include the saved baseline and the
next setting to inspect. If a worker disappears, the coordinator collects
these files and records what the orchestration host actually reports.
Preserve the original run, match and clocks. Until the orchestration owner confirms the old worker
stopped and fresh evidence resolves any pending action, use a non-playing
`recovery` context and keep input idle. Record this even when the child
cannot send a final response. Recovery sends no input and performs no retry.

```sh
basaltw desktop evidence run context /private/match/run.json --context recovery \
  --expect-events 13 --worker-failure opaque unknown unknown \
  --worker-checkpoint /private/match/checkpoint.json \
  --last-action /private/match/last-durable-input.json \
  --artifact /private/match/dispatch-intent.json --json
```

Use whichever files exist. The two named options pin paths and SHA-256 hashes
of existing private JSON. The coordinator can find these in `run show` under
`last_recovery` even after later checkpoints or context changes. The cited
receipt's delivery is recorded separately from the interrupted action's
reported delivery. For example, a completed earlier input cannot resolve a
newer intent with a missing reply. Loss of a response alone leaves worker
state and delivery unknown.

For a bare provider error such as `Bad Request`, use `opaque` unless the host
supplies a cause. If the last input receipt confirms delivery, record
`--worker-failure opaque stopped completed` once the host confirms the worker
stopped. Link the recovered frame alongside the retained receipt in the same
ledger. Inspect that fresh frame for the action's effect and current phase
before continuing the original match. Record a routine context rollover as a
separate checkpoint.

Before reusing a turn's clock anchor, compare the fresh view with the saved
match, turn and phase. Link the new receipt with `evidence run checkpoint`
and record the observed game clock. If the turn changed or its identity is
unclear, discard the old turn anchor. Keep the original run clock and limits.
Stay idle until the pending effect and current turn are established. A new
view alone cannot authorize replay of an input with unknown delivery.

Apply the same recovery during launcher or settings cleanup. If normal Quit
and exit checks are already recorded, retain those receipts. Inspect the
current launcher and affected settings against the saved baseline, record any
restoration already visible, and continue from the first unfinished cleanup
step. Finalize and verify each retained recorder segment under the original run.

The controller first records outcome/partial state, observed findings with
evidence IDs and uncertainty, actual route/settings, coverage gaps and timing.
Then close the owned game normally, verify its task/process outcome, finalize
and verify recorders, and return their exact private handles and any unresolved
operations. Preserve shared services and the owner's control state.

The coordinator turns that compact handoff into the game project's reports.
Do not require the controller to write a second full report packet or reread
the evidence corpus to restate facts. Keep declared settings separate from
observed settings and leave unavailable telemetry unknown. Missing fields are
specific follow-up questions, not grounds to rerun a completed playtest.

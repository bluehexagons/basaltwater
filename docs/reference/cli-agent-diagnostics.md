# Agent diagnostics and storage commands

[Documentation index](cli-setup-services.md)

Select the relevant command below; this is a catalog, not a sequence to run.
Manifest is read-only; doctor is read-only unless `--fix` or `--record` is
selected. Visual comparisons write private evidence; revision captures run a
project command in new worktrees. Blender smoke renders a bundled scene and
retains private evidence. Updates, workspace creation, and maintenance
holds also change state:

```bash
basaltw agent manifest --json
basaltw agent blender smoke --json
basaltw agent visuals compare before.png after.png --json
basaltw agent visuals check pause-menu --review-manifest captures/review.json --json
basaltw agent visuals check-revisions pause-menu --before main --after HEAD --settings ~/capture-settings.json --json
basaltw agent visuals capture --before HEAD~1 --after HEAD --settings ~/capture-settings.json --json -- ./tools/capture-scene --settings '{settings}' --output '{output}'
basaltw agent doctor
basaltw agent doctor --tool codex --tool claude --json
basaltw agent doctor --all-capabilities --json
basaltw agent doctor --capability development --json
basaltw agent resources --json
basaltw agent storage inspect --json
basaltw agent storage list-artifacts --json
basaltw agent storage downloads --json
basaltw agent storage clean-podman --json
basaltw agent backups list ~/repos/project --json
basaltw agent backups restore ~/repos/project
basaltw agent containers inspect --engine podman --json
basaltw agent graphics doctor --context xvfb --json
basaltw agent browser resolve-preview --port 8080 --json
basaltw agent doctor --tool codex --tool opencode --capability browser
basaltw agent doctor --capability browser
basaltw agent doctor --capability t3code --capability host
basaltw agent doctor --capability t3code --capability host --record
basaltw agent doctor --last-record --json
basaltw agent doctor --capability t3code --fix
basaltw agent doctor --capability t3code --wait-for-t3-startup
basaltw agent doctor --t3-connect --json
basaltw agent doctor 10.0.0.10 agent --tool codex --json
basaltw agent update --dry-run
basaltw agent update --tool codex --tool claude
basaltw agent update --json
basaltw agent update 10.0.0.10 agent --tool codex --dry-run
basaltw agent workspace create ~/repos/project api-check --base HEAD --json
basaltw agent workspace list ~/repos/project --json
basaltw agent workspace status WORKTREE --json
basaltw agent workspace remove WORKTREE --dry-run --json
basaltw agent models init ~/repos/project --json
basaltw agent models recommend ~/repos/project coding --available SESSION_MODELS.json --json
basaltw agent models recommend ~/repos/project visual_review --available SESSION_MODELS.json --guidance brief --json
basaltw agent models recommend ~/repos/project review --available T3_CAPABILITIES.json --provider anthropic --json
basaltw agent models recommend ~/repos/project review --available T3_CAPABILITIES.json --provider google --json
basaltw agent models report ~/repos/project --json
basaltw agent maintenance hold --hours 8
basaltw agent maintenance status --json
basaltw agent maintenance release 10.0.0.10 agent
basaltw agent support-bundle --output ~/agent-support.json
```

`agent models recommend` reads a [session inventory and project policy](../../common/agent_skills/basaltwater-subagents/references/model-policy.md).
Optional `--guidance brief` or `--guidance guided` compares all candidates at
that depth for this call only. The JSON result includes `guidance_override`
(`null` by default) and `selection.guidance` for the assignment. If unspecified,
choose a depth. Pass the depth used to `record --guidance`. Settings with too few recent
samples appear in `trial_candidates`. For those with enough samples but low
acceptance, `below_acceptance` gives the matching `accepted` and `samples`
counts and the required fraction `minimum_acceptance`. The separate `report`
includes older outcomes too. No match returns exit 1 with `issue: no_model_match`
and a null selection. A recommendation never launches a worker or writes results.

`agent manifest` lists active tools, desktop application workflows, workspace
conventions and explicit branch-to-deployment mappings. It does not launch
applications or check authentication. Optional committed declarations in
`basaltwater-agent.json` contain reusable project information and intentionally
public deployment mappings; keep personal/private inventory outside Git.
Undeclared mappings remain unknown. See
[environment manifests](../agents/agent-environment.md) and
[desktop development](../workstations/desktop-development.md), including Blender instructions.

`agent skills refresh` updates the current account's installed Basaltwater skills
from the invoked source without running setup. `--dry-run` lists outdated copies.
Each JSON `skills` entry has an `outcome` of `current`, `updated`, `outdated`
(preview only), `skipped` (personal) or `blocked`, with a `reason` for the last
two. Any blocked copy returns exit 1 with `issue: skills_blocked`.
`retired_manifest` is the path of an old generated Antigravity skill list that
was removed, or would be with `--dry-run`, and otherwise null. See
[ownership and recovery](../agents/agent-skill-maintenance.md#reconciliation-and-ownership).

`agent blender smoke` deliberately runs the active PATH's Blender without a
desktop, using a bundled 128 × 128 Cycles CPU scene, eight samples, a fixed seed,
two render threads and disabled denoising. It isolates configuration, scripts,
data and cache paths and disables blend-file Python auto-execution. It retains
`scene.blend`, `render.png`, `settings.json`, `blender.log` and `report.json` in
a new mode-`0700` directory under `~/.local/state/basaltwater/blender/`.
`--output NEW_DIRECTORY` selects a destination with an existing parent; an
existing destination is rejected. `--timeout` accepts 1–600 seconds, default
120; timed-out processes are terminated through the managed command runner.
The command exits nonzero for startup, Python, rendering or artifact-validation
failures and retains available failure evidence. `--json` prints the report.
Success verifies this CPU render path; desktop editing, Eevee, add-ons and GPU
backends remain separate checks. See [Blender workflows](../workstations/desktop-development.md#blender).

`agent blender inspect SOURCE` reports evaluated mesh, material and topology
details for a blend, interchange asset or declarative assembly. For a blend,
`--scene NAME` selects an exact scene in the background process and defaults
to the saved active scene. An unknown scene lists available names. Missing
objects report the active scene and any other scenes containing each object
in the error and in `inspection.missing_objects` in the JSON result.
`inspection.matching_scenes` lists up to 32 scenes containing every requested
object. When a matching scene exists, the CLI prints a retry command and
returns it as literal `retry_argv` in JSON. It uses a fresh managed output
directory. If the requested view layer is unavailable in the matching scenes,
the retry uses the selected scene's default layer.
`--view-layer NAME` selects a view layer within the scene. Inspections report
the layer and flag meshes unavailable to its viewport dependency graph.
Explicitly requested meshes must be evaluated in that layer. Add
`--render-views` to save an orthographic camera plan, or reuse one with
`--view-plan VIEWS.json`. `--material-slots` adds a slot-color view.
`--close-ups COUNT` renders localized findings and `--uv-settings UV.json`
supplies project stretch or texel-density tolerances. The JSON result gives
paths in `view_plan`, `inspection_file` and `images`. See
[asset inspection](../../common/agent_skills/basaltwater-cachyos-desktop/references/blender.md#render-and-compare).

`agent visuals compare` embeds two PNGs and optional `--before-settings` and
`--after-settings` JSON in a standalone viewer with synchronized zoom/scroll,
overlays and pixel differences. `capture` resolves both revisions to commits
and runs the supplied argv in separate managed worktrees with shared settings
and distinct PNG output paths. `--repository` defaults to the current checkout;
`--timeout` bounds each capture to 1–3600 seconds (default 600). Both commands
accept `--output NEW_DIRECTORY` and otherwise use private managed state.
Worktrees, logs and evidence are retained on success or failure; captures never
switch the primary checkout or publish evidence. Read
[visual comparisons](../workstations/visual-comparisons.md) for harness requirements and cleanup.

`agent visuals batch REVIEW.json` builds a standalone PNG gallery. Its version
1 manifest accepts project-labeled variant groups, shared crop references,
and per-pair `vary_keys` for intentionally changed observations. See
[batch review](../workstations/visual-comparison-review.md#review-a-batch).

`agent visuals import-captures PLAN.json --mapping MAPPING.json` applies a
project-defined sidecar mapping to existing PNG pairs and returns a validated
`review_manifest` and gallery. See
[sidecar imports](../workstations/visual-comparison-review.md#import-existing-captures-with-sidecars).

`agent visuals compare-runs BEFORE_CHECK.json AFTER_CHECK.json` pairs the
matching captures from two saved runs of one recipe. The JSON result includes
`viewer` and `batch_report`. Use
`agent visuals contact-sheet BATCH.json --pair ID --crop ID NAME` to export
selected full views and crops as one PNG. Use `--tile-size WIDTH HEIGHT` for
larger tiles and `--quality-grid` for variants linked to a baseline. See
[saved recipe comparisons](../workstations/visual-comparison-review.md#compare-two-saved-recipe-runs)
and [contact sheet exports](../workstations/visual-comparison-review.md#export-a-contact-sheet).

`agent visuals check` runs a declared recipe and retains its private evidence.
Use `--asset-lineage RELATIVE_JSON` with `--review-manifest` to verify and
record the recipe's Blender checkpoint, exported files, and runtime captures.
See [asset round-trip review](../workstations/visual-comparison-review.md#export-and-inspect-the-consumer).
If the recipe declares a `version_check`, it checks the selected executable
before launch and records the result in `tool_version`. See
[recipe version preflight](../workstations/visual-comparison-capture.md#check-a-recipe-tool-version).
When the recipe emits a batch manifest, `--review-manifest RELATIVE_JSON`
also generates a gallery and links it in the check report. See
[recipe gallery generation](../workstations/visual-comparison-capture.md#review-a-recipes-captures).
`agent visuals repeat RECIPE --review-manifest RELATIVE_JSON` measures
full-image and named-crop pixel differences between two runs at one pinned
revision. See [capture repeatability](../workstations/visual-comparison-review.md#measure-capture-repeatability).
`agent visuals check-revisions` runs the same named recipe in two pinned
worktrees with identical requested settings and one case comparison report.
Both commands support opt-in Godot preparation with `--prepare` and an
explicit `--asset-bundle`. See
[case checkpoints](../workstations/visual-comparison-capture.md#retain-case-results-and-captures)
and [native worktree preparation](../workstations/cachyos-development-session.md#prepare-assets-in-a-fresh-worktree).

The default doctor check inventories GitHub CLI, Codex CLI, Claude Code, and
OpenCode. An absent client is optional unless selected with `--tool`. For
example, `basaltw agent doctor --tool codex` fails if Codex is missing.
Installed clients must pass their version checks. The same rules apply to
the tool results saved with `--record`.
Missing credential files are reported as sign-in reminders but do not make an
otherwise installed tool unhealthy. A present Codex file also gets a non-secret
freshness check; known invalid or refresh-overdue ChatGPT credentials make the
Codex doctor result unhealthy.

For OpenCode, `doctor --tool opencode` and `agent auth status HOST USER
--tool opencode` report a saved OpenCode Console browser login separately
from Zen and Go API keys. They query the standard 2.x database read-only
or check the legacy 1.x `auth.json` for keys. An
unreadable database leaves key status unknown. Free models can appear without
a file, and environment variables or an external server can supply different
credentials. Neither check sends a prompt or confirms a plan. See the
[T3 OpenCode check](../agents/t3-providers.md#opencode-through-t3).

For Claude Code, doctor and auth status warn about settings, managed policy,
T3 service environment and T3 instance configuration that can replace the
native login. They list names and paths only and do not change health. See the
[Claude source list](../agents/agent-authentication.md#claude-code-attended-testing).

For Antigravity, `doctor --tool antigravity` and `agent auth status HOST USER
--tool antigravity` similarly report known environment, CLI/config settings,
admin settings, BYOK secrets file presence, and T3 instance overrides by name
and path without changing health. Omitting `--tool` from `agent auth status`
still inspects only `gh`, `codex`, `claude`, and `opencode`. Antigravity
credentials remain managed natively and unverified (`agy login --status` or T3
Code provider settings), and `agent auth set` does not accept `antigravity`.
See [Antigravity CLI](../agents/agent-authentication.md#antigravity-cli).

`--capability browser` additionally verifies managed launchers, MCP registration
for installed compatible agents, and a local Chromium interaction/rendering
smoke test.
`--capability development` inventories managed Godot, Go, nvm/Node, and native
game-development toolchains. It verifies installed engines and compilers,
reports whether matching Godot export templates are visible, checks that Go includes
`gofmt` and a compiler when CGO is enabled, and ensures Node retains the
npm/PNPM baseline promised by `--node`. Both Go probes use the installed
toolchain outside the checkout, with automatic toolchain downloads disabled.
If Go cannot report a valid `CGO_ENABLED` value, doctor reports `go_unusable`.
The native inventory reports saved `--game-dev` selection, fixed compiler/build/
debug commands, and pkg-config module versions without launching graphics or
project scripts. A selected baseline fails when required commands or host
modules are missing. Missing project-owned SDL3, SDL3_image or SDL3_mixer is
reported in `project_bootstrap_required` and does not fail host readiness.
Unsafe selection state remains an explicit failure. See
[Debian native tooling](../agents/project-native-builds.md#debian-native-game-development).
Absent optional toolchains do not fail the capability.
`--capability t3code` checks the managed service, native runtime, pairing helper,
loopback endpoint, GitHub CLI authentication, Git identity and credential
helper, and managed agent skills. Its `--fix` mode can rebuild blocked native
dependencies, configure the GitHub HTTPS helper after a successful login,
enable the service at boot, and restart it when inactive.
When the service returns a valid loopback descriptor, doctor reports the running
server version alongside the executable version in JSON and in readiness records.
A running version that differs from the runtime selected on disk appears as a
warning, for example when an update is staged and a restart is pending.
For a running server, doctor also warns about repeated
[sleep inhibition denials](../agents/t3-service.md#sleep-inhibition-on-headless-hosts)
in the last 64 KiB of the current boot log. This advisory leaves readiness
successful and `--fix` preserves the host's power policy.

The normal check remains a quick snapshot. To wait for T3 Code startup after an
update, opt in with:

```bash
basaltw agent doctor --capability t3code --wait-for-t3-startup
```

This allows up to 30 minutes of actual monotonic waiting for HTTP and service
readiness. Readiness requires three stable checks from the same invocation ID;
a systemd failure ends the wait early. The flag does not require `--fix`, and
leaves a healthy running migration alone. The panel uses this wait after an
update, with its readiness subprocess and outer action budgets including the
wait window. When `--fix` performs native npm dependency repair, it skips that
repair if stopping the service fails or times out, reports the diagnostic, and
leaves T3 readiness unhealthy.

Add `--t3-connect` to include T3 Code readiness and ask the installed T3 CLI
to check its Connect relay. The flag works locally and with `doctor HOST USER`.
The probe requires a running service whose reported version matches the selected
runtime. Otherwise it returns `unavailable` without invoking Connect. A newer
CLI can migrate an offline database even when checking status.
The T3 capability's `connect` JSON object reports a status such as `reachable`,
`unreachable`, `unchecked`, or `disabled`, with the relay client, reachability
cause, or enrollment state when available. It excludes account information,
relay URLs, and verification codes. This live result is advisory and appears
only in the current command output. The readiness exit code and saved record
continue to reflect the local service checks.

For a reachable managed relay, `connect.relay_startup` appears when the last
64 KiB of the current relay log identify a process start and its first
registration. It reports `registration_ms` since relay process start,
`address_family`, `protocol`, and whether an earlier IPv6 dial failed
(`ipv6_dial_failed`). When present, `ipv6_dial_error` classifies the last such
failure before registration as `no_route_to_host`, `network_unreachable`,
`timeout` or `other`. Addresses and process identifiers stay private.
See [relay startup diagnosis](../agents/t3-service.md#diagnose-repeated-relay-transport-stalls).

`--capability host` reports memory and swap headroom, filesystem and bounded
agent-storage use, T3 service cgroup counters, recurring maintenance timer
state, the agent maintenance hold, and pending reboots. The timer check
covers daily host storage maintenance and installed Node, Godot, uv, Codex
authentication, maintenance agent and panel audit jobs. Doctor warns about
inactive timers, missing services and unexpected timer targets. A null
`last_result` means there is no confirmed result, even if systemd reports
success without a recorded exit. Critical filesystem pressure or a recorded
maintenance failure makes the capability unhealthy.
Each maintenance service also saves its outcome when it stops, so the last run
is still reported after a reboot. `last_result_source` is `systemd` while
systemd holds the result and `saved` once it has forgotten it.
`last_completed` is the saved UTC completion time. Cleanup jobs add
`reclaimed_bytes`, and every job lists `deferred` items with a fixed reason
such as `active`, `process_coverage` or `maintenance_running`. Saved details
from a different run than the one systemd reports are left out. A saved run
ended by `SIGTERM`, usually the reboot itself, warns instead of failing.
Root jobs save to `/var/lib/basaltwater-maintenance-results`. Jobs that run as
the setup user keep their details in `~/.local/state/basaltwater/maintenance`,
which doctor reads for its own user only.

For `maintenance.auto-restart-if-needed`, `restart_decision` reports the last
check independently of the current `reboot_pending` flag. Older or unmatched
reports leave the decision null.

| Decision | Meaning |
| --- | --- |
| `not_required` | The check found no reboot marker or newer kernel to review. |
| `kernel_review` | A newer kernel without a reboot marker needs review. |
| `deferred` | See `deferred` for the reason the check or reboot was postponed. |
| `scheduled`, `forced` | The shutdown command succeeded under normal policy or after the force deadline. |
| `schedule_failed` | The service could not confirm scheduling. |
| `build_recovery_required` | An unlocked build slot still has a durable lease. |
| `state_unavailable` | The service could not safely read saved state. |
| `check_failed` | Another check failed. Inspect the [restart service log](../operations/maintenance-timers.md#check-why-a-host-has-not-restarted). |

The host check also reports the current process's affinity, inherited visible cgroup CPU
quota and memory high/max, and timestamped pressure in `workload_limits`.
T3 counters include descendants. `agent resources --json` returns these resource
observations independently on Debian or CachyOS. Missing interfaces stay
unavailable; CPU budget is an upper bound rather than a concurrency setting.
Add `--container-storage` to opt into bounded aggregate Podman/Docker probes;
the flag also includes host checks and supports the remote `HOST USER` form.
Ordinary host checks and support collection do not invoke container engines.

When the agent home and root share a filesystem and report identical usage,
doctor reports disk pressure once and keeps both capacity readings.

Host storage scans share a budget of 500000 entries and a cooperative five-second deadline
across caches, T3 logs and scratch space, Codex packages, Claude Code releases,
T3's managed Antigravity runtime and the workspace.
They count regular file sizes once per inode in each directory tree, skipping
symbolic links, nested mounts and remote filesystems. Check `agent_storage.size_status`
alongside `size_bytes`. For partial scans, `scan_limits` reports which limit
each affected root reached (`entries` or `time`). A `partial` total is a lower bound, `unavailable`
has a null size and `absent` means the directory was missing. Saved readiness
and support snapshots retain these states without paths. A separate listing
reports `codex_release_count` as null if unavailable or over 1024 entries. Use
`basaltw agent storage inspect --path "$HOME/repos" --max-entries 1000000 --timeout 30 --json`
for a deeper scan.

The `browser_cache` warning reports a Playwright cache larger than 5 GiB. Setup
keeps the current and previous browsers of two Playwright runtimes, which can
reach about 4 GiB, and projects can add their own. See why each build is kept with
`basaltw agent storage downloads --json` and the
[retention rules](../agents/storage-cleanup-caches.md#browser-and-node-downloads).

The `claude_releases` warning reports more than 2 GiB under
`~/.local/share/claude/versions`, about six releases. Claude Code's installer
normally keeps three plus any that are running, and it stops pruning when
`~/.local/bin/claude` is not a link into that directory. Check where the
launcher points. `basaltw agent update --tool claude` repairs a launcher left on
Basaltwater's rollback copy.

The `antigravity_runtime` warning reports more than 2 GiB under
`~/.t3/tools/antigravity-acp`. T3 Code shares that managed runtime across
Antigravity instances; inspect or remove an unused downloaded runtime in T3
Code provider settings after disabling Antigravity instances.

`agent storage inspect` prints JSON capacity and cleanup-candidate evidence
without deleting files, reading their contents or creating reports. Default
roots cover caches, Trash, logs, temporary data, managed runtimes, projects,
browser test evidence, other Basaltwater state, sessions and attachments.
A separate metadata-only listing covers session
SQLite/WAL/SHM files, at most 1024 entries in each of `~/.codex`,
`~/.t3/userdata`, and `~/.gemini/antigravity-cli`
(`conversation_summaries.db*`); it never opens databases.
Repeat `--path` for up to eight exact local directories instead. Scans skip
symlinks, nested mounts and remote or unknown filesystems. Defaults are 250000
entries shared across roots, up to 50000 per default root with up to 2000
reserved for each later root, a cooperative 20-second budget, and depth 24.
`--max-entries` accepts 1–2000000 and `--timeout`
accepts 1–60 seconds. Partial and unavailable evidence is explicit; allocated
usage is not a savings guarantee. See [storage cleanup](../agents/storage-cleanup.md)
for retention checks and approved follow-ups.

## Disposable output

Use `basaltw agent storage register-artifact --keep-days 7 --json` as the
managed login account to create a new private directory for reproducible
scratch output. Write into the returned absolute `path` or move only approved
disposable items inside it. The whole directory is eligible for removal.
Keep source, unique data, handoffs and retained evidence elsewhere.

The JSON result includes the account-local `id`, `keep_days` (1–90, default
7) and `eligible_after` (earliest Unix time in seconds). The daily job waits
at least that many days after registration, directory modification and the
latest regular file update. Activity or incomplete inspection can delay it
further. The directory requires local storage with user extended attributes.

- `basaltw agent storage list-artifacts --json` returns up to 256 registrations
  in `items` and flags additional registrations with `truncated`.
- `basaltw agent storage remove-artifact ID --json` removes one registered
  disposable directory immediately after verifying ownership, registration
  metadata and active open files, without waiting for daily maintenance or
  using shell `rm`. If an active process still uses the directory, it returns
  `artifact_in_use` with `effect: "none"`.
- `basaltw agent storage keep-artifact ID --json` cancels cleanup in place.
  Save the returned directory somewhere durable if you need it long term.
  Cancellation cannot recover removed files.

Point `TMPDIR` at the registered directory (or a session scratchpad) for test
suites that write temporary evidence to `os.tmpdir()`. If removing temporary
directories directly with `rm`, supply explicit literal paths rather than
command substitution (`$(...)`) or dynamic variables, which agent removal
safety checks reject.

See [maintenance safeguards](../operations/maintenance-state.md#disposable-agent-output).

## Directory lifespans

Set the retention of an existing directory in your home with an end date or a
written condition, so finished projects, review copies and builds do not stay
forever:

```bash
basaltw agent storage lifespan set /home/agent/repos/example-trial --days 30 --note "Upgrade trial"
basaltw agent storage lifespan set /home/agent/repos/example-lab --until 2030-01-31
basaltw agent storage lifespan set /home/agent/repos/example-copy --when "Search has shipped and its first bug-fix release is out"
basaltw agent storage lifespan list
```

| Rule | When it ends |
| --- | --- |
| `--days N` | After N days without file changes, counted from the day you set it |
| `--until DATE` | After that date, once files have been unchanged for a day |
| `--when TEXT` | A day after someone records that the condition is met |

Setting a lifespan approves later removal of the whole directory, including
ignored files. Setting it again replaces the rule. `clear PATH` forgets the
rule and keeps the directory.

Nothing evaluates a written condition automatically. `list` shows those rules
first with the status `review`. Check the condition against current evidence,
then record what you found:

```bash
basaltw agent storage lifespan met /home/agent/repos/example-copy --evidence "v2.1.1 released, issue 42 closed"
```

[Daily cleanup](../operations/maintenance-state.md#directory-lifespans) removes
directories whose lifespan ended. To do it sooner, preview with
`lifespan clean` and add `--apply`. Each result has a status:

- **`removed`** or **`preview`** · The directory was, or would be, removed.
- **`blocked`** · Something could be lost. The `reason` says what, such as
  uncommitted, stashed or unpushed Git work, recent changes or a running process.
- **`failed`** · Removal stopped. `recovery_path` locates anything already moved.

`list` also reports `replaced` when a different directory now has that path.
Its old rule no longer applies. The command refuses credentials, agent and tool
state, shared roots such as `~/repos`, and directories outside your home.

## Tool download retention

`basaltw agent storage downloads --json` previews the current user's
[retention policy](../agents/storage-cleanup-caches.md#browser-and-node-downloads)
for Playwright, NVM, npx, Node compile and Yarn 2+ caches. It has no apply mode.
Each entry in `caches` includes a status, per-item reasons, candidate bytes
before activity checks and zero removed bytes. An incomplete
inventory returns `ok: false`. A complete inventory can still include downloads
blocked by active processes or limited process visibility. Full user-cache
maintenance rechecks eligibility before deleting anything.

## Podman images

`agent storage clean-podman` previews by default and operates only on the
current user's local, nonroot rootless Podman image cache. Use `--apply` after
reviewing the candidate IDs; `--dry-run` explicitly selects preview and `--json`
returns structured evidence. It removes unused images, including tagged images,
when their image creation age exceeds seven days, or 24 hours during low
graph-root filesystem headroom. The low-headroom threshold follows the dynamic
user-cache target `min(8 GiB, max(2 GiB, total filesystem size / 5))`. Age is
based on image creation metadata, not last use or pull time. The explicit
`io.basaltwater.keep` image label retains an image; tags do not pin images.
Podman v5.4.2 `image prune --all` can clear persistent cache mounts
implicitly, and recursive pruning can remove keep-labelled parent images. The
helper therefore selects eligible images from age, label, and reference
inventory and removes exact full 64-character image IDs, children before
parents, while preserving ancestors of retained images. If an eligible image
has multiple names, it first untags that exact ID with `podman untag ID`, since
image removal otherwise refuses multiple names. It then uses native
`podman image rm --no-prune --ignore ID...` without `--force` or `--all`.
Native non-forced removal protects images referenced by containers; no broad
prune, parent recursion, or storage deletion is used.

Old, unmounted abandoned Buildah working containers may also be removed by
matching exact IDs with `buildah rm`, only after native metadata and same-store
validation and quiet process checks; they use the same container-creation-age
cutoff. Mounted builders and keep-labelled builders are preserved. Rootful,
remote, or unsafe stores are refused. Active build or mutation processes,
incomplete evidence, or failed checks defer cleanup; running work is never
forced. Work in disposable test stores should be considered temporary because
cleanup may remove its resources, and sessions must recreate them as needed.

The helper serializes work with a lock. A timeout leaves completion uncertain;
inspect store state before retrying. Preview IDs and savings are preflight
estimates: shared layers and reference changes can affect actual removals.
Reports show actual filesystem free bytes before and
after separately from reported image size. Readonly container inspection and
preflight remain readonly. Daily full user-cache maintenance invokes this
helper automatically; its `--agent-storage-only` mode does not.
See [authorized Podman cleanup](../agents/storage-cleanup.md#podman-image-cleanup).

## Project cleanup

`agent storage project ABSOLUTE_PROJECT` reads optional project cleanup JSON
and measures declared roots without executing any repository command. The
default path is `.basaltwater/cleanup.json`; `--policy` selects another literal
project-relative path. Script rules describe preview/apply argv; agent rules
describe curation and protected archives. The read-only result includes
`generated_cleanup_commands` with preview/apply argv for generated cleanup
strategies. Defaults are 50000 entries and a 10-second shared scan budget. If
the policy is absent, the result includes an optional starter layout but
creates nothing. Follow existing project tooling and instructions first.

`agent storage clean-generated ABSOLUTE_PROJECT --rule NAME` previews by
default; use `--apply` only after reviewing the planned cleanup. A rule must
name an existing strategy generated from a reviewed version 1 cleanup policy.
`--policy` selects a project-relative JSON policy path. Generated strategies
select exact, disjoint relative directories and cannot overlap preserved paths,
archives, or agent roots. They have no age filter or archive step. The command
never executes policy commands and accepts no arbitrary path arguments. Before
removal, guards check Git tracked files, ownership, private checkout ancestry,
links and mounts, bounded inventory, and active use. Process checks are best
effort; stop jobs using generated files first. Apply requires both explicit
`--apply` and authorized cleanup scope, including writes to target parents when
using an isolated checkout. Existing script and agent rules remain supported.
See [project cleanup](../agents/project-cleanup.md) for policy and strategy
details, and [session retention](../agents/session-retention.md) for app-owned
cleanup.

## Container storage and tool capabilities

`agent containers inspect` observes local storage; repeat `--engine` to narrow
the inventory. `preflight` compares graph-root space with an explicit estimated
uncompressed image size, `--additional-copies` (default 1, range 0–8), and
`--reserve-bytes` (default 1 GiB). It returns nonzero for unknown/insufficient
space; an adequate estimate is never a guarantee. Reclaimable bytes are estimates
and are not free space. No cleanup command is provided. `agent graphics doctor`
requires an explicit Xvfb or existing-display context and reports GLX context
creation/acceleration separately from project rendering, hardware timing,
physical display, HDR and latency. See [project tooling](../agents/project-tooling.md)
for platform-specific use, cleanup proposals, storage migration and cache recipes.

When `--capability` is supplied without `--tool`, doctor checks only the
requested capabilities.
`--all-capabilities` checks browser, development toolchains, host, and T3 Code
readiness and inventories the default terminal tools in the same text or JSON
result. Installed terminal tools are required; absent tools are reported as
optional inventory with `"required": false` and do not make the comprehensive
check fail. Explicit
`--tool` flags make every selected tool required, including an absent one. The
option is mutually exclusive with a narrowed `--capability` selection and works
with the remote `HOST USER` form.
Supplying `HOST USER` runs the same doctor through managed SSH from the control
system and preserves its text or JSON output and exit status. The target must
have been configured by Basaltwater so `/opt/basaltwater` is present. Add
`--key PATH` when the VM uses a non-default SSH identity.

Add `--record` after a deliberate update or reboot to replace the private
readiness record at
`~/.local/state/basaltwater/agent-readiness.json`. A bare `doctor --record`
checks the default terminal tools and adds host readiness plus T3 Code when a
managed T3 installation is present; explicit `--tool` and `--capability`
selections retain their normal narrowing behavior. The mode-`0600` record
contains versions, aggregate checks, warnings, and the current Linux boot ID,
but omits executable and home paths, Git identity, credential contents,
repository contents, and process details. Use `doctor --last-record` to read it
without running checks. That command exits nonzero when the record is unhealthy
or belongs to a previous boot, so it can distinguish fresh post-reboot evidence
from an older successful audit. Both options support the remote `HOST USER`
form. Doctor JSON returns `tools` and `capabilities` in one result object.
Query the saved evidence with `--last-record --json`.

On Debian, a successful final T3 setup reload also refreshes this record with
trigger `t3_setup`. It checks the host, the running T3 service and every
selected agent tool. The earlier `agent_update` report covers only tools that
went through the updater and can reflect temporary disk use during setup.
See [T3 service completion](../agents/t3-service.md) for the receipt fields.

## Native T3 preview readiness

Run on the Linux T3 environment host. `agent browser resolve-preview` connects
to `127.0.0.1` first and tries `::1` if that TCP connection fails, matching
the T3 preview tunnel. Use `--host` to check one address explicitly. It works
with the core CLI on hosts without a managed gateway.

```bash
basaltw agent browser resolve-preview --port 8080 --protocol https --path '/app/?view=details#summary' --json
```

The defaults are HTTP and `/`. The probe sends the path and query with the
T3 preview's `localhost` host name and keeps the fragment in the returned
`navigation.target`. It checks the initial response without following
redirects. HTTPS verifies the certificate for `localhost` using the probe
host's trust store. Add `--profile godot` to check cross-origin isolation
headers. `upstream_url` identifies the endpoint used for the probe, or the first
address if both connection attempts fail. Browser rendering, tunnel
access and client trust need separate checks.

Default output and `--json` return the same result object. Exit status 0
returns a native environment-port target in `navigation`. Status 1 reports an
upstream failure with `issue` and `remediation`, and status 2 reports an
invalid request. Where the gateway utility is installed,
`basaltwater-web preview resolve --route t3` accepts the same flags.
See [T3 preview routing](../agents/browser-t3-preview.md#collaborative-preview-and-private-networks).

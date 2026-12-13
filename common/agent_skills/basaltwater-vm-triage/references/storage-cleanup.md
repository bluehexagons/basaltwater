# Session and storage cleanup review

Read this reference when the task is to inspect or clean old agent sessions,
logs, screenshots, videos, or project outputs. Start with
[`basaltw agent storage inspect`](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/storage-cleanup.md)
for metadata-only size, age, and owner evidence, then read the full
[session retention workflow](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/session-retention.md).
Use `--summary --json` for the initial inventory, then inspect selected `--path`
roots without `--summary` for ownership and other details before cleanup.

Use `basaltw agent storage list-artifacts --json` to review scratch directories
already registered for daily cleanup. Cancel a registration with
`basaltw agent storage keep-artifact ID --json` before relying on its contents.
For new disposable work use [registered scratch storage](https://github.com/bluehexagons/basaltwater/blob/main/docs/reference/cli-agent-diagnostics.md#disposable-output).

Read `inspection_context` before comparing owners across CLI/MCP views. Numeric
owners and ID maps describe the observer and its parent namespace, not
necessarily the host. A `1000 0 1` map alone does not prove host-root ownership.
`proc_self_pid_matches=false` can explain `ps` failing with `lookup self`; it
does not prove an idle host. Go installation metadata and Podman can also be
unavailable inside a sandbox. Keep safety guards and request the specific
authorized host-side check instead of repeating a follow-up with unchanged
access or recommending chown/reinstallation from namespace evidence.

New storage task templates use `storage_operation=review`: the account host
worker supplies timestamped inventory and native previews before the sandboxed
model starts. Use those observations with their own coverage limits. Propose
one fixed `storage_operation` (`npm-content-cache`, `go-build-cache`, or
`podman-images`) for operator approval when appropriate. These execute on the
host without interpreting prompt commands, accept no custom paths/argv, and
recheck activity before mutation. Use workspace mode, existing workspace, fresh
persistence, once, no network/temp writes/additional write grants. npm selects
only default `~/.npm/_cacache`; Go preserves modules/toolchains; Podman approval
covers the documented age/reference policy at execution time. Keep custom
generated/evidence/browser cleanup with its reviewed owner workflow. See
[host storage operations](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/storage-cleanup.md#host-evidence-and-approved-cache-operations).

`npm cache verify` is a mutation: it garbage-collects cache entries, even when
called offline. Use metadata inspection of the exact `_cacache` for read-only
reviews. Within approved cleanup scope, `npm --cache /exact/cache cache clean
--force` evicts downloaded content; preserve configuration and active `_npx`
installations and check for package-manager activity first. An EROFS failure
does not authorize retrying through another integration; unchanged total bytes
do not establish that no entry changed.

## Bounded classification

Use the inventory's `cleanup_convention` labels and referenced checks for Go,
Playwright and project toolchain caches. Read the
[shared cache conventions](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/storage-cleanup-caches.md#shared-cache-conventions)
when relevant. Preview the full maintenance policy for Playwright and NVM
with `basaltw agent storage downloads --json`. Candidate bytes precede activity
checks. Review per-item reasons and preserve browsers needed by unregistered
projects outside the usual workspaces. Toolchain archives need installer/lock
and checksum checks; preserve required installed tools and export templates.
For Go build-cache cleanup, preview `basaltw agent storage clean-go-build --json`
and add `--apply` within approved scope. Its shared activity check distinguishes
verified waiting `go run` wrappers from builds; follow reported deferrals rather
than treating every Go process as a build or bypassing the guard. Module-cache
cleanup remains separate.

For authorized rootless Podman cleanup, preview
`basaltw agent storage clean-podman --json` and use `--apply` only after
reviewing candidates. It targets old unused testing images, including tagged
images, and old unmounted abandoned Buildah working containers. Ordinary
containers, mounted/pinned builders, volumes and persistent cache mounts are
retained. Tags do not pin images; the explicit `io.basaltwater.keep` label does.
Retention uses creation time, not last use. Exact native image removal disables
parent pruning; broad `image prune --all` also clears persistent cache mounts
on some Podman versions. The full policy, safety guards, dynamic age threshold, and
verification limits are in the [Podman cleanup reference](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/storage-cleanup.md#podman-image-cleanup).

Classify only a selected, bounded file list or a few relevant log excerpts.
Prefer metadata, counters, and app-owned inventories before content. Where
delegation is supported, use Luna at medium reasoning and standard service for
bounded classification. Use low only for trivial deterministic work, and
high/xhigh when concrete complexity warrants it. Return a tiny ranked finding list
with evidence offsets or paths, confidence, and the next owner-app check.

Do not send bulk logs, transcripts, base64, private database contents, or
unredacted session material to a model. Redact selected excerpts before
classification. If an unattended runner has no delegation capability, use
deterministic local summaries and report what remains uncertain instead of
dumping the source material into the task prompt or report.

## Retention decision

Check active, scheduled, shared, and resume dependencies in the owner app.
Export or checkpoint useful context, and preserve selected screenshots/videos
with session/task provenance and an archive index for timeline use. Obtain
explicit retention approval before removal, and use only a verified supported
owner-app removal control. T3 archive/unarchive/settle controls do not include
deletion or promise space reclamation. Do not remove or edit session files or
SQLite state directly, and do not call internal helpers as a cleanup API.

The project inventory command,
`basaltw agent storage project /absolute/repo --json`, reads
`.basaltwater/cleanup.json` (or `--policy relative/path.json`) and describes
preview/apply argv and agent archive instructions. It never executes commands.
Honor existing project tooling and layouts first; use the standard generated,
review and archive layout only if the project lacks suitable conventions.
Inspection creates nothing. See [project cleanup](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/project-cleanup.md)
for policy and archive details. Treat inspection as an inventory aid, not
approval or execution.

When cleanup is the requested outcome, resolve bounded classification in the
current pass and prepare an exact cleanup for approval. Preserve ambiguous mixed
build/evidence roots and consider smaller proven disposable targets. Put ranked
paths, measured bytes, retention decisions and the next action in the visible
summary. An investigation follow-up must end with an apply-ready proposal or a
specific missing operator decision. Once cleanup is approved, recheck targets,
apply it and report available space before/after; do not inherit the initial
review's no-removal restriction into the approved action.

A reviewed `generated` rule can use the shared preview command
`basaltw agent storage clean-generated /absolute/repo --rule RULE_NAME`.
It checks the exact declared directories without running project scripts;
removal needs explicit `--apply` within authorized scope. Grant follow-up writes
to the selected directories and their parents for guarded isolation, not the
whole home. Stop project jobs first. Script and agent rules keep their own
reviewed workflows; a generated rule cannot overlap protected or curated paths.

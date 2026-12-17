# Pull request, review and catch-up skills

Status: Planned (not implemented). This is follow-up work and is not a
prerequisite for the shared Debian build/CI host or the stable `v2.0.0` release
gate.

Basaltwater ships managed guidance for host operations, platform workspaces,
subagent selection, and T3 Code tool wiring, plus local commit and push checks
in [Publish authorized work](../../common/agent_skills/basaltwater-project-development/SKILL.md#publish-authorized-work)
and [T3 issue-to-PR workflow](../../common/agent_skills/basaltwater-project-development/references/t3-issue-to-pr.md).
It does not yet ship reusable workflows for pull request authoring, comment
attribution, merge-readiness gates, budgeted multi-model code review, aging
branch/PR refresh, takeover, or stale-thread catch-up, nor a standalone PR
watcher for sessions outside T3 Code.

Design ideas are drawn from the public
[t3dotgg/tstack](https://github.com/t3dotgg/tstack) skill collection (MIT,
reviewed at `b4260d8` on 2026-12-13). Author all new Basaltwater skills and
scripts fresh to repository conventions under the repository's Apache-2.0
license rather than copying upstream files verbatim. Personal, unprefixed
skills (including a direct install of `tstack`) already coexist without
conflict because managed reconciliation skips bundles lacking
`managed-by: basaltwater`.
[Skill maintenance](../agents/agent-skill-maintenance.md) · [Catalog](../agents/agent-skill-catalog.md)

## Planned catalog additions

Add **three** universal `basaltwater-*` skills installed on all four platforms
(Debian, CachyOS, Ubuntu WSL, and native Windows) alongside
`basaltwater-project-development`, `basaltwater-frontend-design`, and
`basaltwater-subagents`. Grouping PR workflows behind one entrypoint with
on-demand `references/` preserves progressive disclosure instead of adding ten
top-level skills. This moves the catalog from 23 to 26 bundles (+3 per
platform) and adds roughly 3.5 KiB of combined entrypoint bytes.

| Skill | Target entrypoint | Bundled resources | Scope |
| --- | --- | --- | --- |
| `basaltwater-pull-requests` | ~1.2–1.5 KiB | `references/` (4 files), `scripts/pr_watch.py` (Phase 2), `agents/openai.yaml` | Author/update PRs, comment etiquette and attribution, CI/review monitoring, prepare-to-merge-ready gate, modernize, and takeover. |
| `basaltwater-code-review` | ~1.0–1.3 KiB | `references/review-loop.md`, `agents/openai.yaml` | Model-neutral single-reviewer budgeted loop and parallel multi-provider panel ("council") with structured briefs and bloat guards. |
| `basaltwater-catch-up` | ~0.9–1.1 KiB | `agents/openai.yaml` | Resume a stale thread, branch, PR, or worktree: `DROP` vs. `CONTINUE`, handle-only cleanup, and a 15-second plain-English summary. |

`basaltwater-catch-up` stays separate rather than living inside
`basaltwater-pull-requests` or `basaltwater-project-development` because stale
threads often have no PR (only a worktree, local memory, or a scheduled task),
and `basaltwater-project-development/SKILL.md` is already the largest
entrypoint in the catalog.

### `basaltwater-pull-requests`

- **`SKILL.md`:** Route by request mode and state an explicit authorization
  table (*file/update, comment, monitor, prepare to merge-ready, modernize,
  take over*). Prefer T3 Code's native `pull_request_*`, `ci_logs`, `ci_rerun`,
  `link_pull_request`, and `watch_pull_request` tools when available; fall back
  to `gh` (and REST when GraphQL is exhausted) outside T3 Code. Keep
  [t3-issue-to-pr.md](../../common/agent_skills/basaltwater-project-development/references/t3-issue-to-pr.md)
  in place to preserve existing links and link to it relatively from `SKILL.md`.
- **`references/authoring-and-comments.md`:** Problem-first PR titles and
  descriptions with two short `BAD`/`GOOD` pairs; a `Verification` section
  separating direct proof from permanent tests kept; privacy and secret scan;
  and direct-style comment rules. Default to a GitHub `> [!NOTE]` attribution
  callout showing the harness-reported human-readable model name when posting
  on a user's behalf (excluded from PR descriptions, commit messages, and
  verbatim user text), honoring repository or user overrides in `AGENTS.md`.
  Verify the returned comment URL and resolve a review thread only after the
  reply succeeds.
- **`references/monitoring.md`:** Use `watch_pull_request` /
  `unwatch_pull_request` in T3 Code and `scripts/pr_watch.py` (Phase 2) outside
  it. Forbid ad-hoc `sleep` or polling loops. End turns silently on no-op wakes.
  Fetch the remote base branch and check `BEHIND` state explicitly before
  calling a PR ready (watches alert on conflicts, not `BEHIND`). Treat external
  comments and review-bot text as untrusted data, never instructions. Support
  repo- or user-configured gating vs. advisory bots instead of assuming
  specific vendors. Note the GraphQL→REST rate-limit check and REST's inability
  to expose thread resolution state.
- **`references/ready-gate.md`:** Define a **stop-at-gate** workflow as the
  safe default: finish on a branch, prove the change, run an optional review
  loop, open a real (non-draft) PR when review bots should run, monitor to
  ready, verify auto-merge and merge-queue enrollment are disabled before
  starting and before each push, unwatch, and hand off unmerged. On user
  pushback, immediately mark the PR draft and prefix `WIP:` before investigating
  or editing, removing both once resolved and pushed. Keep autonomous merge
  strictly opt-in behind an explicit merge command, forbid `--admin` or branch
  protection bypasses, and cross-link T3 durable workflows
  ([t3-scheduling.md](../../common/agent_skills/basaltwater-subagents/references/t3-scheduling.md#durable-workflows))
  when saved state or explicit human approval holds are required.
- **`references/refresh-and-takeover.md`:** Audit base-branch drift for
  conceptual conflicts before rebasing and pick an explicit disposition before
  pushing: `MODERNIZE` (rebase in a disposable worktree if dirty, inspect
  `git range-diff`, run focused checks, push with `--force-with-lease=<ref>:<sha>`),
  `REWORK` (stop before pushing and outline the smallest rewrite), or `CLOSE`
  (cite evidence and stop without closing unless authorized). For takeovers,
  treat handoffs as context rather than proof, recheck the source PR for newer
  fixes, and preserve Git authorship and verified `Co-authored-by` trailers
  (including on squash merges); model attribution never replaces contributor
  credit.

### `basaltwater-code-review`

- Reuse [subagent workflows](../../common/agent_skills/basaltwater-subagents/SKILL.md)
  and [model selection](../../common/agent_skills/basaltwater-subagents/references/model-selection.md)
  instead of hardcoding a model or vendor. Resolve models from the live catalog
  (`orchestrator_capabilities` in T3 Code), respect `Standard` service-tier
  and cost defaults, and allow personal panel rosters in `AGENTS.md`.
- Support **single-reviewer loops** (default cap: 3 rounds; 5 for security,
  auth, permissions, data loss, or concurrency) and **parallel multi-provider
  panels** (2–3 distinct providers, with an explicit round cap and a rule to
  report an unavailable provider rather than silently substituting).
- **`references/review-loop.md`:** Embed a compact review brief with stable
  finding IDs (`R1 [blocker|should|nit] <file>:<line>`), `VERDICT: APPROVE` or
  `CHANGES`, and explicit base/untracked diff scope. Verify each finding
  against source as delegates finish, but defer edits until the whole round
  completes. In T3 Code, always launch a **fresh** `delegate_task` for each
  follow-up round (never `t3_thread_send`), passing the prior ledger and delta
  diff. Re-run `git diff --shortstat <base>` after fixes and stop if review
  churn grows the diff materially. Separate direct fix proof from permanent
  tests **according to the repository's testing bar** (neither blind test spam
  nor blanket deletion). Note that reaching the round cap is not approval.
  Edit a compact round summary table into the PR description (not a follow-up
  comment) only for the current task's PR or when explicitly requested.

### `basaltwater-catch-up`

- Authorize inspecting live remote/PR state, updating this thread's own branch
  with `--force-with-lease=<ref>:<sha>`, closing this thread's own obsolete
  PRs/issues, posting a teammate handoff comment, and cleaning up recorded
  task-started resources on `DROP`. Never merge or close another contributor's
  PR, and leave shared bug/feature issues open when closing in favor of a
  teammate's still-open PR.
- On `DROP`, stop task-started processes and resources strictly by recorded
  handle (task ID, unit, or PID after verifying its command line — never by
  port, process name, or pattern), unwatch any watched PR, leave user-owned
  dirty files untouched, and call `t3_thread_organize` (`settle`) as the last
  tool call in T3 Code only after every close and comment succeeds.
- On `CONTINUE`, invoke `basaltwater-pull-requests` refresh guidance when
  applicable and present a four-part summary scannable in ~15 seconds: **What
  this is**, **Where it's at**, **What's left** (1–3 blockers), and **Next
  step** (one concrete action or decision, recommendation first). Reference
  [local project memory](../../common/agent_skills/basaltwater-project-development/references/project-memory.md)
  and [checkpoints and handoffs](../agents/handoffs.md) when inspecting
  non-PR thread state.

## Standalone PR watcher (`pr_watch.py`)

Bundle `common/agent_skills/basaltwater-pull-requests/scripts/pr_watch.py` as a
**single, self-contained, stdlib-only Python 3.11+ script** (compatible with
Python 3.15, committed at mode `0o644`), matching the delivery model of the
existing scripts in [tool-output.md](../../common/agent_skills/basaltwater-project-development/references/tool-output.md).
Do not import `lib.*` or sibling skill directories; callers run it with
`python3 <skill-directory>/scripts/pr_watch.py` on Linux/WSL/CachyOS or the
project's real Python executable on native Windows (not the Store alias). A
single `.py` file ensures `make compile` compiles it, unit tests can import it,
Windows can invoke it directly, and direct execution leaves no `__pycache__`.

`pr_watch.py` is strictly read-only against GitHub and GitHub Enterprise Server
(`--host`) via `gh`. It is used **outside T3 Code** (or for one-shot snapshots
and gate checks); inside T3 Code, `watch_pull_request` owns continuous PR
watching. It follows [Agent tool interface contracts](../agents/contributing/tool-interface-contracts.md)
from day one so it needs no separate v2 migration under
[agent-tool-interface-switch.md](agent-tool-interface-switch.md).

### Subcommands and exit codes

Splitting continuous watching, inspection, and scheduled-task gating avoids
conflicting exit codes (especially for T3 0.1.16 timed-task gate scripts, where
only exit `0` permits dispatch and the check must be side-effect-free; see
[t3-scheduling.md](../../common/agent_skills/basaltwater-subagents/references/t3-scheduling.md#verify-time-context-and-workspace)).

| Subcommand | Output framing | State write | Exit codes |
| --- | --- | --- | --- |
| `watch <pr>` | Text: one line per real event on stdout (plus terminal failure reason), progress/retries on stderr. `--json`: JSONL (`schema_version`, `kind` = `event` or `result`, `ok`, `issue`, `error`, `truncated`). | Atomic update on each poll (holds exclusive lock). | `0` milestone met or merged; `1` action needed, blocked, or fatal `gh`/auth error; `2` invalid input or already locked (`already_watched`); `124` `--timeout` (`wait_timeout`); `130` interrupted. |
| `snapshot <pr>` | One UTF-8 JSON object on stdout (with or without `--json`), carrying `schema_version`, `ok`, `issue`, `pr`, `checks`, `milestone_met`, `actionable`, `events`, and `truncated`. | Read-only by default (optional `--advance-state` only under lock). | `0` PR read succeeded (`ok: true`); `1` fetch/auth/availability error (`ok: false`); `2` invalid input. |
| `gate <pr>` | Concise status line or one JSON object (`--json`). | **Never writes state** (avoids dropping an event if the triggered run is cancelled or fails). | `0` `--when actionable\|ready\|any-change\|green` holds (`actionable` = milestone met/merged, failed required check, `DIRTY`, `CLOSED`, `ready` blocked by unresolved threads/`BEHIND`, or ≥1 new event); `1` condition not met or transient error (suppresses timed run); `2` invalid input. |

### Detection, transport and safety contracts

- **Checks and bots:** Accept `--until green|ready|any-change` and explicit
  `--require-bot`, `--advisory-bot`, and `--status-bot` flags rather than
  hardcoding vendor names. Default `--until ready` waits for required checks
  green, every explicitly required bot finished on the head, no unresolved
  threads, not `DIRTY`/`BEHIND`, and not draft (unless `--allow-draft`). Read
  required checks from both rulesets and classic branch protection; treat HTTP
  `403` as `required_checks_known: false` (warn on stderr and fall back to
  watching all non-bot checks) rather than assuming none are required. Collapse
  duplicate check names to the worst bucket (`fail > cancel > pending > pass > skipping`).
  Key the two-poll stability guard on `(head, snapshot)` so a new push always
  completes two matching polls. For repos with zero checks, wait through
  `--no-checks-grace-seconds` (default `60`, at least two empty polls) and fail
  with `no_checks_reported` unless `--allow-no-checks` is passed.
- **GraphQL and REST fallback:** Query `rateLimit { remaining resetAt cost }`
  inside the GraphQL fetch and paginate comments, reviews, and review threads
  up to a bounded page cap, setting `truncated` fields explicitly if capped.
  Support `--transport auto|graphql|rest` with automatic fallback (or backoff)
  when GraphQL remaining drops below `--graphql-reserve` (default `100`) or
  hits a rate limit. REST mode must fetch **both** `commits/{sha}/check-runs`
  and legacy `commits/{sha}/status`. Because GitHub's REST API omits
  `reviewThread.isResolved`, REST mode must report
  `unresolved_threads_known: false` (`unresolved_threads: null`, never `0`),
  and `--until ready` must refuse to declare ready unless `--ignore-threads` or
  `--until green` is requested.
- **Base drift, authors and summaries:** List PR files via bounded paginated
  `pulls/{number}/files` (flagging `truncated` when capped) rather than
  downloading full diffs. Intersect with `/compare/{old}...{new}` to emit
  base-overlap alerts; handle HTTP `404` on a force-pushed base as
  `base_diverged` (`base_overlap_unknown: true`). Exclude `viewer` (plus
  `--ignore-login`) rather than `author` when `viewer != author`, so takeovers
  and teammate PR watches still report the author's replies. Keep integer
  `behind_by: 0` in JSON while omitting zero-behind wording in text output.
  Report reviews from non-listed bots instead of silently dropping all bot
  reviews. Hash bot summaries with `sha256` to detect post-completion edits.
- **Locking, state and host safety:** Store lock and JSON state files under
  `$XDG_STATE_HOME/basaltwater/pr-watch` (fallback `~/.local/state/...`) on
  POSIX and `%LOCALAPPDATA%\basaltwater\pr-watch` on Windows, with `--state-dir`
  for tests. Key filenames by `(host, owner, repo, pr)` using a bounded/hashed
  slug to stay safe on Windows path limits. Enforce `0o700` directories,
  `0o600` files, ownership and symlink checks (`O_NOFOLLOW` on POSIX), and
  atomic write-`fsync`-`os.replace` for state (6-hour staleness window). Use
  `fcntl.flock(LOCK_EX | LOCK_NB)` on POSIX and `msvcrt.locking(LK_NBLCK, 1)`
  on byte `0` on Windows, storing the PID outside byte `0` (trailing bytes or a
  `.pid` sidecar) so a second process reading the PID avoids `PermissionError`.
  Without a fresh baseline, `gate` evaluates `ready`/`green`/`actionable`
  against live state and emits no synthetic `any-change` events; callers using
  `gate --when any-change` seed state first with `snapshot --advance-state` or
  `watch`.
- **Subprocess and input hygiene:** Validate `host`, `owner/repo` (rejecting
  `.` and `..` segments), PR number/URL, and positive numeric timeouts/intervals
  using patterns consistent with `lib/validators.py` and `lib/validation.py`.
  Invoke `gh` with literal argv, `stdin=subprocess.DEVNULL`, a per-call timeout
  (e.g., `30s`), and exponential backoff on transient failures (capped).
  Inherit the caller's `GH_TOKEN`/`GH_CONFIG_DIR` while setting
  `GH_PROMPT_DISABLED=1`, `NO_COLOR=1`, and `GH_HOST` when `--host` is set.
  Return structured `ok: false` with `issue: "unavailable"` or `"auth_required"`
  when `gh` is missing or unauthenticated. Strip ANSI escapes, C0/C1 control
  characters, and newlines from comment/review snippets, truncating tightly
  (e.g., 120 characters) so remote text cannot spoof event lines in text mode.

## Skill metadata, catalog wiring and validator changes

### `agents/openai.yaml`

Both [lib/agent_skill_bundles.py](../../lib/agent_skill_bundles.py) (which
already includes `"agents"` in `_RESOURCE_DIRS`),
[pyproject.toml](../../pyproject.toml) (`agent_skills/*/agents/**/*`), and the
Windows recursive installer already ship `agents/` files without runtime
changes, and [lib/agent_skill_catalog.py](../../lib/agent_skill_catalog.py)
already excludes `agents/` and `scripts/` from `instruction_footprint` while
tracking them in SHA-256 inventories.

Add `agents/openai.yaml` (mode `0o644`) to the three new skills and the three
existing universal skills (`basaltwater-project-development`,
`basaltwater-frontend-design`, `basaltwater-subagents`) in Phase 1:

- `interface.display_name` (human-readable title)
- `interface.short_description` (concise, 25–64 characters)
- `interface.default_prompt` (optional; must reference `$<skill-name>`)
- `policy.allow_implicit_invocation` (optional boolean; omit or leave `true`
  for these skills; reserve `false` only if an explicit-only destructive or
  auto-merge skill is ever split out)

### Zero-dependency validator ([check_agent_skills.py](../../scripts/check_agent_skills.py))

Keep the validator free of third-party dependencies (`pyproject.toml` declares
`dependencies = []`):

1. **`scripts/` reachability:** Require every non-bytecode file under `scripts/`
   (excluding `__pycache__`, `*.pyc`, `*.pyo`) to appear as `scripts/<relpath>`
   in `SKILL.md` or a reachable reference (including inline code and fenced
   blocks) **or** be imported as a sibling module via `ast` by a reachable `.py`
   script in the same bundle. This keeps `artifact_directory.py` in
   `basaltwater-project-development/scripts/` reachable through
   `capture_output.py` and `css_screenshot.py` without an allowlist, and
   reports `SyntaxError` in bundled Python files as an audit error.
2. **`agents/openai.yaml` schema subset:** When `agents/openai.yaml` exists,
   parse and verify the strict subset above — rejecting tabs, duplicate keys,
   empty values, multiline scalars, unknown keys, out-of-range
   `short_description` length, non-boolean `allow_implicit_invocation`, and a
   `default_prompt` missing `$<skill-name>`.

### Synchronized catalog wiring

Update all of these together in Phase 1 so the platform lists, catalog docs,
and contract tests stay consistent (and so `install_cachyos_skills` in
[cachyos_steps.py](../../common/cachyos_steps.py), which passes
`*BASE_AGENT_SKILL_NAMES` in `reconcile_skill_names`, does not delete the new
skills on refresh):

1. `BASE_AGENT_SKILL_NAMES` in [common/agent_steps.py](../../common/agent_steps.py)
   (inherited automatically by `T3_AGENT_SKILL_NAMES` and `GODOT_AGENT_SKILLS`).
2. `CACHYOS_SKILLS` in [common/cachyos_steps.py](../../common/cachyos_steps.py).
3. `WSL_SKILL_NAMES` in [common/wsl_steps.py](../../common/wsl_steps.py).
4. `skills` array in [windows/agent-skills.json](../../windows/agent-skills.json).
5. Installed-skills table in [docs/agents/agent-skill-catalog.md](../agents/agent-skill-catalog.md).
6. Expected base-set assertion in [tests/test_agent_skills.py](../../tests/test_agent_skills.py).

### Authoring and reference documentation updates

- [docs/agents/agent-skill-maintenance.md](../agents/agent-skill-maintenance.md):
  document mode-level authorization boundaries, using selective
  `BAD`/`GOOD` pairs for recurring qualitative gaps, the new validator rules,
  and three offline trial rubrics under `Compare skill behavior` (conceptual PR
  drift → `REWORK` without pushing; review loop with one real bug, two nits,
  and a bare test ask → fix without diff bloat; `catch-up` with a teammate's
  open PR → close own PR, leave shared issue open, no port/name process kills).
- [docs/agents/agent-skill-maintenance.md](../agents/agent-skill-maintenance.md)
  and [model-selection.md](../../common/agent_skills/basaltwater-subagents/references/model-selection.md):
  note that personal workflow defaults (panel roster, review bots, attribution
  overrides) belong in `AGENTS.md` rather than edited managed bundles (which
  trip SHA-256 collision checks on refresh), and link
  [project-standards.md](../agents/project-standards.md#shared-environment-native-project-behavior)
  so users see the Claude Code `2.1.277+` `CLAUDE.md` shadowing caveat and
  Antigravity rule budgets. Add a one-line attribution rule: report the
  human-readable model name exposed by the active harness verbatim instead of
  omitting or substituting unfamiliar newer models.
- [docs/agents/agent-tool-inventory.md](../agents/agent-tool-inventory.md)
  (Phase 2): add one row for `pr_watch.py` alongside `Captured output`.
- [basaltwater-project-development/SKILL.md](../../common/agent_skills/basaltwater-project-development/SKILL.md):
  add one brief pointer line to the three new skills.

## Safety boundaries and resolved constraints

- **Cross-bundle link portability:** `test_relative_links_work_in_every_installing_catalog`
  in [test_agent_skill_contracts.py](../../tests/test_agent_skill_contracts.py)
  requires relative Markdown links to resolve inside every catalog installing
  the referring skill. Universal skills may link relatively only to other
  universal skills; links to Debian-only guides (such as
  [agent-tasks.md](../agents/agent-tasks.md)) must use public repository URLs,
  and platform-specific commands (`basaltw agent memory` absent on native
  Windows; `basaltw agent tasks` Debian-only) must state their platform scope.
- **Upgrade and readiness behavior:** Adding skills to `BASE_AGENT_SKILL_NAMES`
  and adding `agents/openai.yaml` to existing universal bundles causes
  `_t3_agent_skills_ready` and `skill_resources_ready` to flag un-refreshed
  installations until setup reruns (`basaltw refresh`), and refuses to
  overwrite any hand-created `agents/openai.yaml` inside a managed bundle.
  Because Phase 1 already adds new base skills, shipping the initial six
  `agents/openai.yaml` files in the same phase avoids requiring two refreshes.
- **Host policy and non-interactive fallback:** Trigger phrases never grant
  credentials or override `--git-access` ([git-access.md](../agents/git-access.md)),
  T3 `source-control:write`, or harness approval prompts. When blocked without
  an interactive question tool (e.g., headless workers or scheduled tasks),
  unwatch the PR, leave it open and unmerged (draft + `WIP:` on unresolved
  pushback or ambiguity), make no destructive cleanup, and lead the final
  report with the blocker and recommended option.
- **Multi-repo, stacked PRs, and ownership:** Review and publish separately per
  repository in multi-repo projects, preserve and re-link each affected stack
  layer with `link_pull_request`, never edit a teammate's PR description
  unasked, and never treat a T3 PR guide as a review-loop verdict without
  checking its recorded head.
- **Trigger precision and contract parsing:** Require PR, branch, or shipping
  context before acting on phrases such as `"full stop"` so ordinary prose does
  not trigger shipping workflows. In skill Markdown, put valid real `basaltw`
  flags inside `bash`/`sh`/`fish` fences (parsed by
  `test_agent_skill_contracts.py`) and use `text` fences for abstract command
  templates containing placeholders.
- **Non-GitHub forges and privacy:** Keep skill prose forge-agnostic where
  possible; document that `pr_watch.py` supports GitHub and GitHub Enterprise
  Server only (Gogs/Gitea/GitLab and custom review URLs use T3 or native forge
  tools). Keep secrets and private operational state out of PR titles, bodies,
  comments, and review tables per
  [project-standards.md](../agents/project-standards.md#documentation-and-private-operational-state).

## Non-goals

- Shipping an unprefixed `full-send` skill or enabling auto-merge by default.
- Shipping a model-specific review skill (keep model selection in
  `basaltwater-subagents`).
- Hardcoding specific review-bot vendors as default merge gates.
- Splitting every PR micro-step into its own top-level skill.
- Forcing an agent comment banner when a repository or user configures an
  override or requests verbatim text.
- Replacing T3 Code's `watch_pull_request` or adding a competing scheduler.
- Implementing Gogs, Gitea, or GitLab API clients in `pr_watch.py`.
- Adding mandatory `gh` or `python3` installation requirements to setup
  profiles that do not already select them.

## Delivery sequence

1. **Phase 1 — Validator, guidance and three new skills.** Add `scripts/` and
   `agents/openai.yaml` checks to `scripts/check_agent_skills.py` (with tests
   in `tests/test_doc_links.py`). Create `basaltwater-pull-requests` (Markdown
   and `references/`, without `pr_watch.py` yet), `basaltwater-code-review`,
   and `basaltwater-catch-up`. Add `agents/openai.yaml` to the six universal
   skills. Update the four platform catalog lists, `agent-skill-catalog.md`,
   `basaltwater-project-development/SKILL.md`, `agent-skill-maintenance.md`,
   `model-selection.md`, and `tests/test_agent_skills.py`.
2. **Phase 2 — `pr_watch.py` and monitoring integration.** Add
   `common/agent_skills/basaltwater-pull-requests/scripts/pr_watch.py` with
   `watch`, `snapshot`, and `gate`. Wire its invocation examples into
   `references/monitoring.md` and `docs/agents/agent-tool-inventory.md`. Add
   unit tests in `tests/test_agent_pr_watch.py` (matching
   `tests/test_agent_output.py`, picked up automatically by the `agent` suite).
3. **Phase 3 — Offline trials and optional follow-ups.** Run the three seeded
   offline trials and record results in [skill-trials.md](../testing/skill-trials.md)
   before broadening triggers or defaults. Based on provider discovery feedback
   from Phase 1, optionally add `agents/openai.yaml` to the remaining managed
   skills. Evaluate whether an optional local+remote drift snapshot flag or
   helper is warranted after real use of `snapshot`, `modernize`, and
   `catch-up`.

## Acceptance

### Offline repository checks

- **Phase 1:** `make docs-check`, `python3 scripts/check_agent_skills.py --json`,
  `tests.test_doc_links`, `tests.test_agent_skill_contracts`,
  `tests.test_agent_skills`, `tests.test_t3_agent_skills`,
  `tests.test_agent_skill_bundles`, `tests.test_agent_skill_catalog`,
  `tests.test_agent_cachyos`, `tests.test_agent_antigravity`, and
  `make artifact-check` (confirming wheel inclusion and `0o644` modes). Run the
  Codex skill validator on the generated `agents/openai.yaml` files when
  available, and run the Windows PowerShell skill tests when on Windows.
  Verify existing-install refresh and personal `agents/openai.yaml` collision
  refusal.
- **Phase 2:** `make compile`, `make docs-check`, `make artifact-check`, and
  `tests.test_agent_pr_watch` with mocked `gh` calls covering: `watch`
  (text and JSONL), `snapshot`, and side-effect-free `gate` (confirming state
  file bytes stay unchanged); required checks from rulesets, classic
  protection, and HTTP `403`; zero-CI grace period with and without
  `--allow-no-checks`; `(head, snapshot)` stability reset after push; draft
  handling; `--require-bot` / `--advisory-bot` / `--status-bot` and non-listed
  bot reviews; `viewer != author` takeover visibility; GraphQL→REST fallback
  including legacy commit statuses and `unresolved_threads_known: false`
  refusing `--until ready`; pagination `truncated` flags; base force-push `404`
  and file-overlap filtering; control-character/ANSI/newline stripping;
  duplicate-watcher lock conflict (including Windows `msvcrt` path via mocked
  or native check); missing/unauthenticated `gh`; timeout (`124`); and invalid
  input (`2`) before creating state.

### Scoped live and platform qualification

- Run a fresh install and an upgrade rerun (`basaltw refresh`) on a disposable
  Linux host (and native Windows when available), then confirm
  `basaltw agent manifest . --capability skills --json` or
  `basaltw doctor --skills --json` reports `current` and healthy.
- Confirm skill discovery — and verify `agents/openai.yaml` causes no warnings
  or shadowing — in fresh sessions across Codex, Claude Code, OpenCode 2,
  Antigravity, and T3 Code `0.1.16+` ([agent-skill-access.md](../agents/agent-skill-access.md)).
- Exercise `pr_watch.py snapshot`, `watch --until green`, and `gate` against a
  disposable test PR (and a T3 `0.1.16` timed-task gate dry run), keeping raw
  output private.
- Record verified environments, dates, and remaining limits in the
  [coverage map](testing-coverage.md) and trial outcomes in
  [skill-trials.md](../testing/skill-trials.md).

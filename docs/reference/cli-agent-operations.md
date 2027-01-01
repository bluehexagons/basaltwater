# Agent workflows and maintenance commands

[Documentation index](cli-setup-services.md)

## Deployment receipts

Run on the deployment host from the project checkout. The command after
`--` is the project's normal release switch or deployment command. Omit it
to verify an existing deployment. After activation or a restart, the HTTP
checks retry transient failures for up to 15 seconds each. Use `--wait` to
adjust that window or set it to zero for a single request per endpoint.

```bash
basaltw agent deployment-receipt --revision "$RELEASE_SHA" \
  --restart-unit example-api.service --user-units \
  --loopback-url http://127.0.0.1:8080/health \
  --lan-url https://game.example.test:8449/health \
  --json -- ./scripts/switch-release "$RELEASE_SHA"
```

Both health URLs must return HTTP 2xx and one `X-Release-Revision` header
containing the full lowercase Git commit hash of the running build.
`--revision-header NAME` selects a different header. Each requested
`--restart-unit NAME.service` gets its own result. Omit `--user-units`
to address the system manager. The command uses the caller's existing
systemd permissions.

The receipt records activation, restarts, HTTP health, and revision matches.
Failed activation or restart marks dependent steps skipped. Both HTTP
checks originate on the command host, and the LAN check uses that host's
certificate trust. Open the LAN URL on the intended client device to verify
its own routing and trust. A failed check returns nonzero. Activation output
goes to stderr, while `--json` writes the receipt to stdout for saving in
private state. The project's activation command owns rollback.

## Disposable browser test instances

On a Linux agent VM with local rootless Podman, use an existing test image
that serves HTTP on `0.0.0.0:PORT` inside the container. The image's entrypoint
must support running as the current account's numeric UID and GID. Supply
optional image command arguments after `--`.

```bash
basaltw agent test-instance --image localhost/example-game:test --port 8080 \
  --health-path /health --sqlite-snapshot /private/fixtures/game.sqlite3 \
  --database-env APP_DATABASE --seconds 900 --json
```

Supply an offline, checkpointed SQLite snapshot without sidecar files. The
wrapper copies it into a private directory under `/var/tmp` and exposes only the
copy to the container at the path in `--database-env`. Omit the snapshot for
an app that seeds its own fixtures. Use a fixture image with test settings
and accounts. The instance uses a fresh internal network, a randomly assigned
IPv4 loopback port, and no host credential or project mounts. Use the printed
URL in managed Playwright on the same VM after checking browser readiness.
The readiness request runs from the VM and requires HTTP 2xx.

Leave the command running while testing. When `--seconds` elapses after the
container starts, the wrapper removes the container, network, and copied
fixture and exits successfully if the instance reached readiness. Ctrl+C and
SIGTERM also trigger cleanup. Podman enforces a backup cutoff with up to 30
seconds of grace if the wrapper is killed. In that case, use its reported
`bw-test-…` name to locate its container, network, and matching private
directory under `/var/tmp`. If the wrapper cannot confirm Podman cleanup,
it exits nonzero and reports the directory it retained. Remove the directory
after the container and network are gone.

## Agent workspaces

`agent workspace` provides local task isolation for concurrent agents. `create`
places a dedicated `agent/TASK` branch below
`~/.local/share/basaltwater/worktrees`, leaving the primary checkout's files
untouched. `list` and `status` report branch, commit, and dirty state without
printing changed file names. `list --json` returns a `workspaces` array.
The default base is the primary checkout's `HEAD`;
creation does not fetch remote refs or copy uncommitted changes. To start from
current remote main, fetch it first and pass `--base origin/main`. `remove`
accepts only a registered worktree below that managed root, refuses dirty or
untracked work, requires an explicit ownership record and a branch merged
into the primary checkout's current `HEAD`, and never has a
force mode. Use its `--dry-run` before cleanup.
`create --branch feature/NAME` supports named feature branches; `adopt` explicitly
registers an existing worktree. `group TASK --repository PATH` reports owned
matching worktrees across repeatable repository selections. Branch naming alone
does not authorize removal, including for legacy `agent/*` worktrees.

`status` also reports the primary repository, its current branch and commit,
and `merged_into_primary`. Normal merges preserve the ancestry required by
cleanup; cherry-pick and squash require later source-branch integration or
retaining the worktree. The parent owns integration and removal. See the
[complete workflow](../agents/agent-subagents.md).

## Model recommendations and evidence

`agent models init REPOSITORY` creates `.basaltwater/agent-models.json` in the
primary checkout and refuses to overwrite existing policies. `recommend
REPOSITORY TASK_CLASS --available JSON_FILE` intersects current session
capabilities with verified project rates and reviewed results. Inspect
`selection.guidance` for briefing depth and `price_band` for the rate used.
For standalone Antigravity use `--agy-models TEXT_FILE` with stdout from
a successful `agy models` command in place of `--available`. The selector
never launches a worker. `--provider openai|anthropic|google` picks the catalog
and task route. Supply it for an inventory matching several providers. With
T3 capabilities JSON, `--provider-instance INSTANCE_ID` selects the exact
`providerInstanceId` when several instances share a driver.
OpenAI Astra and Claude Fable require `--premium-reason JUSTIFICATION`
(formerly `--astra-reason`). The selector uses reviewed efforts through `xhigh`
and Standard service where the provider exposes a choice. No match returns
nonzero with a null selection.

`record REPOSITORY --task CLASS --model ID --effort EFFORT --outcome
accepted|reworked|failed --validation TEXT` stores the parent's outcome in
`.basaltwater/agent-model-results.json`. Supply `--guidance brief|guided` to
record a departure from the task or model setting. Optional `--cost-usd`, `--seconds`,
`--rework-minutes`, and `--attempts` retain observed cost, latency, rework, and
retry evidence. Unavailable billing stays unknown. `report REPOSITORY` groups
history by task, evaluation version, exact model, effort and guidance. All four commands
emit JSON and accept `--json`. A new model ID in a supported family needs a
project catalog edit, not a code change. See [model choices and adaptation](../agents/agent-subagents.md).

## Maintenance and task state

`agent maintenance hold` creates or renews a private automatic-restart hold
for 8 hours by default. `--hours N` accepts 1–72 hours, `status` reports the
active or expired deadline, and `release` is idempotent. An invalid marker
fails safe and should be released and recreated. The optional `HOST USER` form
runs the same operation as the target account through managed SSH. A hold does
not override `--auto-restart-force-days`; once that deadline is reached, the
restart proceeds even if a session, hold, or recognized workload remains.

`agent tasks` operates on the current non-root account's shared task state.
`create TASK_JSON` defaults to an inactive draft; choose `--run-now` or
`--schedule` to activate it. `--request-key` deduplicates retried creation.
`start_at` in the settings schedules an explicit first run, including Once.
`update TASK_ID TASK_JSON` changes only supplied settings. `show` reports its
checkpoint and conversation/workspace bindings; `history --limit N` reads
retained history beyond the panel's latest 40 records. `receipt TASK_ID RUN_ID`
reads exact evidence, including for a removed task. `list` omits prompts and
run output by default. Use `--history-limit N` for 0–40 recent runs and `--full`
when the full saved prompts and run output are needed.
`notify TASK_ID MESSAGE
--key KEY` wakes enabled work with deduplicated event evidence. `worker` runs
the independent foreground scheduler; `--once` handles currently due work.
`mcp` exposes read-only stdio tools, with explicit `--allow-write` for task
controls. All inspection and lifecycle commands emit JSON and accept `--json`.
See [persistent tasks](../agents/agent-tasks.md) for settings, budgets, managed workspaces,
recovery and stable-version T3 integration limits.

`agent memory` stores account-local project notes, todos, and references to
existing private secret files outside Git. Every action accepts `--project`
(default `.`); Git worktrees share their common Git directory's scope.
`list --limit N --query TEXT` returns bounded metadata without bodies or secret
paths. `get NAME --kind note|todo|secret` reads one selected record; secret mode
returns a checked path without reading its contents. `put NAME --file PATH|-`
creates only by default; `--if-revision N` is required to update existing entries.
Secret mode registers an existing private file and rejects stdin values.
`remove` and `reopen` require observed revisions. Todo `claim --owner LABEL`
returns a token; `renew` and `finish` require its live `--claim-token`.
All commands emit JSON and accept `--json`. These records do not schedule work
or grant permissions. See [local project memory](../agents/agent-memory.md) for privacy,
lease expiry, atomic writes, limits, and recovery.

## Diagnostics and updates

`agent support-bundle` composes a stable local JSON snapshot from the agent,
T3 Code, browser, host, and maintenance diagnostics. It includes aggregate T3
log sizes and counts, not log text. It also records the Basaltwater project
version, validated source commit, and dirty-state boolean when available, while
omitting the source branch. Browser diagnostics retain the safe-coordinate,
private-evidence, WebGL-settle, and launcher-security states so a stale or
unsafe managed launcher remains identifiable in a support artifact. Tool paths,
home paths, Git identity, repository contents and status names, prompts,
sessions, and credential contents are omitted. Without `--output` it prints
JSON. With `--output`, the command writes a new file below the current user's
home with mode `0600` and returns a `support_bundle` artifact whose `path`
locates it. Browser configuration is inventoried without starting
Chromium; add `--browser-smoke` when it is relevant to exercise an explicitly
installed Playwright fallback for the report.
Manifest and support share the [installation provenance contract](../agents/agent-environment.md):
recorded `setup_snapshot` and observed `running_source` remain separate. A
checkout commit does not create a setup receipt. Add `--container-storage` for
aggregate engine/storage data; graph-root paths, image names, labels, registry
URLs and cgroup paths remain excluded. Graphics probes are always separate.

Use `basaltw agent doctor --tool antigravity` to check the path and version
of `agy` and list credential and routing overrides by name. Inspect T3's
binary selection and sign-in in its provider settings. Use `agy update` for
standalone updates and `AGY_CLI_DISABLE_AUTO_UPDATE=true` to disable automatic
updates. T3 updates its managed runtime or a writable native `~/.local/bin/agy`
through provider settings.

`agent update` deliberately updates installed user-managed terminal agents; it
is never run by an automatic host timer. With no `--tool` selection, it skips
absent or externally managed agents. An explicit `--tool` selection still
reports a missing or externally managed executable as an error. The command
uses each vendor's supported path: OpenAI's standalone installer for Codex,
`claude update`, and `opencode upgrade`. It refuses executables resolved
outside the current user's home so package-manager installations remain under
their package manager. It must be run as the account that owns that home and
reports the exact executable path being updated; `/home/developer/.local/bin/codex` and
`/home/agent/.local/bin/codex` are separate installations.
Before changing a tool it checks `--version` and `--help`, retains the previous
executable, writes an atomic `in_progress` record, and repeats both checks after
the vendor updater exits. A changed or unusable executable is rolled back when
the update fails. Non-secret results are stored with mode `0600` in
`~/.local/state/basaltwater/agent-tools.json`; one prior executable per tool is
retained in the adjacent `agent-backups` directory, except as described below
for Claude Code's native installer. Codex installer bytes are
downloaded before execution with a size limit and their observed SHA-256 is
recorded, but upstream does not publish a pinned digest through this installer
contract, so the hash is audit evidence rather than independent publisher
verification.

Claude Code's native installer keeps `~/.local/bin/claude` as a link into
`~/.local/share/claude/versions` and moves only a link of that form. For
that layout the retained copy is a hard link to the selected release, kept
only while the update runs. A successful update removes it and records the
earlier release under `versions` instead, so the installer's later pruning
frees that space. Rollback points the launcher
back at the earlier release and restores the file if it was pruned, which
keeps the launcher under the installer's control. The next update also
repairs a launcher that an earlier Basaltwater rollback left on the backup
copy. Without that repair, Claude Code would treat the launcher as custom:
it would stop moving it to new versions and would stop pruning old ones.
In the standard posture Claude Code's background auto-updater is the
primary update path and changes versions between Basaltwater updates. Its
installer keeps the previous release beside the current one, so Basaltwater
does not try to replace that recovery. `basaltw agent update --tool claude`
remains an on-demand verified update that rolls back only a failed attempt.
The hardened posture turns the background updater off, which makes this
command the update path.
OpenCode 2 installed in `~/.opencode/bin` likewise updates itself in the
standard posture through the [setting setup adds](cli-setup-services.md#opencode-upgrade);
`basaltw agent update --tool opencode` runs `opencode upgrade` on demand.

After a non-dry-run update, the command also checks the selected terminal
tools and host readiness, adds T3 Code readiness when that managed service is
present, and saves the redacted readiness record described above. An unhealthy
post-update result or failure to persist it makes the update command exit
nonzero even when the vendor updater itself succeeded. Inspect the evidence
with `basaltw agent doctor --last-record`. Update JSON output carries per-tool
results in `tools` and the check in `readiness` when it ran. The setup-internal invocation uses
`--tools-only-readiness` so an unrelated pre-existing T3 or host condition does
not make a successful terminal-agent update fail. The complete host/T3 result is
still stored and a warning points to the follow-up check; run the default
command or `basaltw agent doctor --capability host --capability t3code` for
the full audit.

The optional `HOST USER` form runs that update as the target VM user. Run
`basaltw agent update HOST USER --dry-run`, then repeat it without
`--dry-run` to apply. It does not use sudo or update another user's
installation. Remote doctor and update use the workspace `known_hosts` file
with strict host-key checking, like other managed SSH operations.

Setup reruns still skip the official installer when a selected command is
already available, then reconcile selected user-installed terminal agents
through the verified updater. Executables owned outside the target user's home
are left to their package manager. Use `basaltw agent update` for an
agent-only update outside setup or when you want to select tools explicitly.
Codex-enabled setup reruns also perform one bounded authentication freshness
check before the updater, giving renewable credentials a chance to recover on
an infrequently started VM. Setup verifies the selected terminal tools after
the update without making an unrelated pre-existing T3 or host condition block
that update; use the composite doctor command above when those broader
conditions need to be audited.
For example, when an operator is logged in as another account:

```bash
sudo -u agent -H sh -lc \
  'cd /home/agent && basaltw agent update --tool codex'
```

The updater resets the working directory and user-scoped environment before
calling the vendor installer, so the invoking account's home and PATH do not
leak into the update.

For a deliberately chosen vendor update outside Basaltwater, verify the
installed tool's supported update mechanism and use its owning account and
home directory. The managed command above supplies those settings and adds
preflight checks and rollback.

Credential rotation does not rebuild the VM or overwrite repositories:

```bash
basaltw agent auth set 10.0.0.10 agent --tool gh --file /run/secrets/gh-hosts.yml
basaltw agent auth login 10.0.0.10 agent --open-browser
basaltw agent auth status 10.0.0.10 agent --json
python3 basaltwater.py agent auth login 10.0.0.10 agent --method api-key
```

`auth set` accepts a controller-local file or interactive source selection.
For GitHub, enter a token at the hidden prompt or select a protected file.
Rotation never reads the controller login or keyring. GitHub input is filtered to `github.com` and is installed with an atomic mode-`0600`
replacement. Status reports installation, credential file metadata, safe Codex
refresh and cached-token dates, the GitHub authentication check, and the names
of selected Claude environment overrides. Pass `--tool antigravity` to inspect
Antigravity override names and paths (`auth set` does not accept `antigravity`).
Credential contents and override values stay private. Normal setup preserves
existing credentials except for a safe refresh of known-outdated Codex auth.
Use `auth login` for Codex
reauthorization, [native Claude sign-in](../agents/agent-authentication.md#claude-code-attended-testing)
for Claude subscriptions, and `auth set` for authorized explicit file imports.
`auth login` defaults to a target-owned ChatGPT subscription session. The
controller prints a device URL/code; `--open-browser` optionally opens the URL.
It needs no local Codex installation. Explicit `--method api-key` accepts a
hidden prompt, `--api-key-file PATH`, or `--api-key-stdin` and warns that API
usage is separately billed rather than covered by the ChatGPT subscription.
Keys never enter argv or setup history. Credential pulling is removed; see
[Agent authentication](../agents/agent-authentication.md#authorize-codex-on-a-target).

The normal restart policy protects [live agent work and maintenance holds](../operations/maintenance-holds.md).
Hosts without managed coding agents also protect non-idle human logins.
An idle terminal, a multiplexer, a worktree or an independent build or Git
process alone does not defer a reboot. Check the
[restart timer and last result](../operations/maintenance-timers.md#check-why-a-host-has-not-restarted)
to see when the host checked for updates requiring a reboot. Most profiles can
force a reboot after seven days by default. For a host running long unattended agent
tasks, use both `--no-auto-restart` and `--auto-restart-force-days 0` only if
automatic restarts must be fully disabled, then manage pending security
reboots explicitly.

# Release compatibility and qualification

[Documentation index](t3-code.md)

## Stable feature baseline

As checked on **2026-12-19 UTC**, GitHub and npm both report **0.1.17** as
stable. Check AUR/WinGet availability and the installed desktop version
separately. This release retains Orchestrator V2 and service launcher protocol
4, with support for protocol 3 launchers during remote updates. Use compatible
V2 releases for the server and its desktop and mobile clients.
[Upstream release notes](https://github.com/pingdotgg/t3code/releases/tag/v0.1.17)

The Basaltwater v2.0.0 qualification starts with fresh T3 installations and
existing Orchestrator V2 installations. See the
[deprecated migration procedure](t3-service.md#orchestration-v2-thread-migration)
for legacy T3 state.

The release's recommended provider versions are Codex **0.159+**, Claude Code
**2.1.301+**, OpenCode 2 **2.0.18+**, and Pi **1.0+**.
The [provider compatibility manifest](https://github.com/pingdotgg/t3code/blob/v0.1.17/apps/server/src/provider/model-manifest.json)
also marks Codex 0.156+, Claude Code 2.1.280+ and Pi 0.84.3+ supported; distinguish recommended
versions from minimum support. Inspect **Settings → Providers** for the selected account,
binary, version, and readiness. Setup manages only selected Basaltwater
providers; T3's additional Pi, Muse Code, Grok Build, and ACP Registry choices
do not imply that Basaltwater installed, authenticated, or qualified them.
Antigravity recommends **1.5.22 to below 2**. The manifest marks
Antigravity versions below **1.5.1** broken. The bundled Codex chat default
is `gpt-6.3-astra`, which requires Codex **0.177.3+**. Check the selected
instance's live catalog before requesting that model.

See [model selection](agent-subagents.md) for Standard service and context
guidance.

### Agent workflow integration

The [0.1.17 integration](t3-releases/0.1.17.md) records the current runtime,
feature coverage and disposable upgrade checks. Earlier checks are in the
[0.1.16](t3-releases/0.1.16.md), [0.1.15](t3-releases/0.1.15.md),
[0.1.14](t3-releases/0.1.14.md), [0.1.13](t3-releases/0.1.13.md),
[0.1.12](t3-releases/0.1.12.md), [0.1.11](t3-releases/0.1.11.md), [0.1.10](t3-releases/0.1.10.md),
[0.1.9](t3-releases/0.1.9.md), and [0.1.8](t3-releases/0.1.8.md) records.

In disposable Linux tests, a T3 0.1.11 server relayed the nested path and query
returned by `basaltw agent browser resolve-preview` over an authenticated
WebSocket. The server rejected tunnel requests when started with the host
setting off. Direct resolver checks covered IPv4 and IPv6 loopback, a trusted
HTTPS certificate for `localhost`, an untrusted issuer, and a wrong host name.

The sparse worktree preflight agreed with a fresh Git sparse checkout and left
the source checkout and Git configuration intact. The T3 0.1.11 worktree API
created the predicted sparse checkout and rejected a revision with missing
committed patterns. Native desktop and mobile rendering, thread setup actions,
and live issue and PR operations require their own qualification.

Use the relevant shared reference instead of copying upstream UI/tool details:

| Work | Integration boundary |
| --- | --- |
| Delegation, linked environments and worktrees | Follow injected session instructions and the [orchestration reference](../../common/agent_skills/basaltwater-subagents/references/t3-orchestration.md). T3 owns thread/worktree binding; shell directory changes do not rebind a thread. Linked environments require deliberate enrollment and apply caller/peer access ceilings. |
| Schedules, workflows and PR monitoring | Use [native scheduling and workflows](../../common/agent_skills/basaltwater-subagents/references/t3-scheduling.md) and PR watches for T3-owned work. Independent Basaltwater tasks have their own context, permissions and tools. Choose one scheduler per job. |
| Issues, PRs, and CI checks | Use the [issue-to-PR workflow](../../common/agent_skills/basaltwater-project-development/references/t3-issue-to-pr.md) for tracker context, authoring, and check results within the active connection's grants. |
| Goals, resume, project actions and visual replies | Use the [shared workflow](../../common/agent_skills/basaltwater-project-development/references/t3-workflows.md). T3 supports goals for Codex/Claude/OpenCode and native stopped-thread continuation. Keep project commands canonical and inspect settle actions before cleanup. |
| Pairing, Connect device approval and outside agents | Use [operations](../../common/agent_skills/basaltwater-t3code/references/operations.md) and upstream [device approval](https://github.com/pingdotgg/t3code/blob/v0.1.11/docs/user/remote-access.md#approve-new-devices). Initial relay configuration uses the [host workflow](../services/device-pairing.md#t3-connect-management). |
| Additional providers and guest collaboration | Review [ACP Registry and local commands](../../common/agent_skills/basaltwater-t3code/references/operations.md#additional-providers) for provider ownership, or [guest links](../../common/agent_skills/basaltwater-t3code/references/operations.md#guest-links) for owner-approved collaboration on one thread. |
| Updates, policy and service recovery | Use [managed updates](../../common/agent_skills/basaltwater-t3code/references/updates.md). Preserve downgrade guards, administrator policy and selected provider/package ownership. |

OpenCode 2 uses the separate `@opencode/cli` package and converts its shared
database on first run. A T3 update does not migrate Basaltwater's managed
OpenCode installation. [Full Linux setup](../reference/cli-setup-services.md#opencode-upgrade)
uses the stable 2.x channel with a private recovery copy. Check the matching
provider hook, T3 discovery and a supervised model turn separately.
Use at least OpenCode **2.2.6** for native goals and other OpenCode 2 workflows.
This is the first release with the fix for CVE-2026-154438 and the minimum
accepted by native Windows setup and its doctor. The managed Linux installer
and context hook already require **2.5.1** or later in the stable 2.x channel.
[OpenCode security advisory](https://github.com/anomalyco/opencode/security/advisories/GHSA-6rrh-crf8-pfvx)

On 2026-12-17 UTC, the managed Linux installer selected 2.6.1 in a disposable
Debian home, and `opencode models --standalone` returned a model catalog.
Authenticated turns and existing database migration still require separate checks.

T3 owns its agent cgroup/resource priorities and supported keep-awake behavior.
For deliberate Debian memory protection, use upstream `t3 service protect`
only within an authorized host-tuning operation; it may require sudo and a
service restart. It targets the upstream service, not CachyOS's separate web
unit or desktop. See [upstream service protection](https://github.com/pingdotgg/t3code/blob/v0.1.10/docs/user/background-service.md#keep-the-server-responsive-when-agents-use-all-memory).

Native Windows 0.1.10 adds an upstream background service. Basaltwater continues
to manage the packaged desktop; read the [platform boundary](../../common/agent_skills/basaltwater-project-development/references/t3-platforms.md#windows-background-service)
before a deliberate migration. Setup does not create a second service.

Refresh delivers shared skills through each platform's existing bundles.
Updating this repository does not refresh other machines or reload an active
provider session. Outside setup, finish the current turn and use **Restart
agent session** to reload one thread without restarting the whole server.

### Claude Code before sign-in

On 2026-12-15 UTC, Claude Code 2.1.347 and T3 0.1.16 passed the required
[Debian readiness checks](t3-providers.md#claude-code-through-t3).
The running T3 provider catalog listed Claude models and reported that
delegation required sign-in. Native status returned exit 1 and
`loggedIn: false`. The native doctor found no installation problems and
received HTTP 200 from both the API and sign-in endpoints.

Separately, an initialization-only check used the installed Claude executable
and the [matching SDK](../plans/claude-code-integration.md#status) in an
empty working directory with hooks and MCP servers disabled. It found all
15 installed Basaltwater skills with matching descriptions. SDK settings
resolution confirmed the managed context windows and compaction percentage.
Repeating discovery with an empty custom `CLAUDE_CONFIG_DIR` found none of
the default catalog's skills. No prompt was sent.
Authenticated turns, skill invocation, billing and
approval behavior still require an attended test.

### Claude Code with sign-in

On 2026-12-16 UTC, T3 0.1.16 launched Claude Code 2.1.348 on a Debian agent
VM with native Claude subscription sign-in, Opus 5.5, adaptive thinking and
**Full access**. Native status reported `loggedIn: true` through first-party
Claude sign-in. The session loaded the repository `AGENTS.md` and the 15
installed Basaltwater skills. It then completed edit, test, commit and push
turns, including T3 MCP calls. It kept running 2.1.348 after the launcher
moved to 2.1.349.

The **Supervised** approve and deny check, the `/status` billing review, turn
cancellation and a fresh session after a setup refresh remain untested. Keep
account and billing details out of Git.

### Feature ownership and reduction candidates

Use T3 as the owner of coding-session behavior and Basaltwater as the owner of
machine preparation, host operations and recovery. Existing independent tasks,
worktrees and history remain supported; this review does not migrate or delete
them. The web panel now links to T3’s discovered HTTPS workspace, removes its duplicate
updater, and limits its starter catalog to host operations. Existing saved tasks
remain supported. Follow the [panel handoff and schedule migration](../services/web-panel.md#t3-code-workspace).
Consider the remaining reductions below when evolving the integration:

| Area | Preferred owner and next step | Retain in Basaltwater |
| --- | --- | --- |
| Interactive goals and continuation | T3's native Codex/Claude/OpenCode goals and Resume; avoid a second continuation loop around a T3 thread | Independent Codex tasks with lifetime limits, checkpoints and receipts |
| Ordinary prompts, schedules, workflows and PR monitoring | T3 scheduled tasks for one prompt, beta Workflows for durable stages and human questions, and native PR watches | Host jobs that must operate independently of T3 and fixed storage operations |
| Worktrees, scratch, captures and logs | T3's opt-in retention for its own data; native numbered-log expiry has no aggregate byte cap, so it does not fully replace Basaltwater cleanup | Basaltwater-owned worktrees, the 256 MiB rotated-log cap, runtime rollback protection, credential redaction, host pressure inventory and recovery |
| Pairing and remote access | T3's native account linking, relay controls and Connect device approval; the duplicate portal console and root restart bridge have been removed | Direct/private-LAN enrollment, gateway TLS and source restrictions, other hosted services |
| Browser and power management | Native [T3 preview](browser-t3-preview.md#collaborative-preview-and-private-networks) for development ports and native keep-awake behavior for T3 work | Independently reachable HTTPS previews, terminal-agent Playwright, application test suites, desktop access and host readiness |
| Updates and client documentation | T3's updater and tagged manuals; the panel updater has been removed | Initial installation, package ownership, setup reconciliation, security policy and failed-start recovery |

Before retiring a duplicate, inventory its users and saved state, establish the
replacement's required controls, and supply migration/rollback instructions.
In particular, T3 goals do not establish Basaltwater's lifetime attempt/deadline/
token accounting, and Connect device approval is not a root-execution broker.
Do not enable cleanup, change access policy, or install a Windows service as
part of an ordinary integration refresh.

### Stable feature qualification

The shared [client workflow reference](../../common/agent_skills/basaltwater-project-development/references/t3-workflows.md)
ships in the existing project-development bundle on Debian, CachyOS, native
Windows, and Ubuntu WSL. The shared scheduling reference also covers 0.1.7's
one-time triggers and 0.1.8's fresh-session mode. No additional skill catalog entry is needed.

On Debian, rerun the saved setup or use the installed refresh command to
reconcile stable T3 and deliver updated skills. Inspect the refresh and
completion results, then run the T3/host doctor and verify a provider turn and
terminal. The upstream unit supplies 0.1.6's resource priorities. Service
protection remains an explicit host-tuning operation, separate from refresh.
[Debian refresh](../reference/command-line.md#refresh-this-machine)

Native Windows refresh delivers the same shared workflows through its existing
bundle catalog; WinGet availability and the running desktop version must be
checked separately. Ubuntu WSL refresh must advance the pinned Basaltwater
source to refresh Linux guidance, independently of the Windows client update.
See [Windows refresh](../workstations/windows-tool-selection.md#review-selections-from-a-checkout)
and [WSL source refresh](../workstations/windows-wsl.md#manage-and-recover).
These repository changes do not remotely refresh other machines or establish
native Windows/WSL or Debian systemd lifecycle qualification.

These are required live checks, **not completed qualification evidence**. Run
them on disposable systems with the exact candidate commit and compatible stable
client/server. Record the provider executable/version and model, runtime and
permission modes, service versus desktop environment, checked result, and any
blocked step. Mocked tests and service HTTP readiness cannot qualify these paths.

| Case | Required evidence |
| --- | --- |
| Providers and updates | Fresh stable setup and a supported V2-to-V2 update with a matching client, selected Codex/Claude combinations, private recovery copy, pairing permissions, authenticated provider turn, and terminal. Qualify OpenCode 2 separately before claiming support. |
| 0.1.17 updates and client workflows | Verify advance downloads, deferred activation and failed-update recovery on a managed service. With matching clients, check GitHub account selection through T3 and an agent, terminal browser links with default and custom `BROWSER`, and transfer of No project threads and files between disposable linked peers. |
| 0.1.16 client and relay | On disposable peers, test direct pairing through Connect, access during a relay outage, revocation, automatic transport fallback and an explicit transport override. Verify thread groups, desktop thread windows, the subagent panel, terminal search and quoting file selections. Check attachment limits on local, direct Tailscale and managed HTTPS routes separately. |
| 0.1.16 handoff and schedules | Test LFS pointer transfer and trusted fetch, child branches with staged and unstaged changes, and the report of work left behind. Exercise passing, failing and timed-out schedule gates, a missing bound checkout, manual dispatch and webhooks. |
| 0.1.15 Connect and policy | Use a disposable account and host to verify enrollment approval and cancellation, automatic connection and per-device opt-out. Confirm that policy disables a saved peer link while revocation remains available. |
| 0.1.15 updates and workflows | Exercise a managed failed update with a symlinked WAL database and verify recovery. Test handoff with initialized submodules and the destination's **Skip** setting, restart recovery of a fixed-time task and workflow, and saved custom review links with and without supported checks. Verify Antigravity discovery, fallback and sign-in on the selected environment. |
| 0.1.14 tools and provider access | On the owning environment, verify the MCP gateway opt-in, import without copying credentials, project override, private sign-in, and effective tools after session restart. Confirm provider usage history and account matching honor each provider's consent. |
| 0.1.14 workflows and client permissions | Check run lookup for an issue or PR opened by a workflow, worktree setup with and without project-command permission, and HTML preview and publication with inline content and with local files under Full access. Exercise Jira Cloud tracker binding and check public versus internal comment scope on a disposable service project. |
| 0.1.13 workflows and worktrees | Verify subject lookup from issue/PR views, queueing and capacity release across workflow versions and named pools, and recovery across a managed restart. Verify isolated local delegation in a Git-rooted and a plain-folder project, including each child's actual base and checkout. Cancel worktree setup with edits in a side chat sharing the checkout and confirm they survive. |
| 0.1.13 client and service | Verify device stop and stop-all against disposable simulators/emulators, file path copy, GBK/GB18030 display and diffs, full prompt stash handling, and host-side pairing instructions without credentials in boot logs. Exercise commit confirmation and backup retention during a native update. |
| 0.1.12 projects and workflows | Verify automatic discovery, tracked and ignored folders, actual base and diff per checkout, shared paths, and custom layout approval, refusal and recovery. Check a workflow's opt-in gate, persisted results and human wait across restart, duplicate starts/deliveries, and safe resume/cancel. |
| 0.1.12 client access | Verify linked-thread read-only streaming, direct connect with allowed grants, denial without reachability or permission, and map link creation and revocation on disposable peers. Check MCP sign-in for remote Codex and Claude with an attended account, plus large-file rendering and Apple Speech on supported desktop clients. |
| 0.1.11 workflows | Verify native desktop/mobile remote loopback and desktop port forwarding through supported routes. Check setting and managed-policy tunnel shutdown, streamed fallback, private CA behavior, device and peer-link renewal and revocation, and initial Connect linking with the host grant. Check keyed thread-launch retry, sparse worktree setup, tracker grants and thread links, and authorized PR/CI actions on disposable repositories. |
| 0.1.10 workflows | Qualify protocol-3 launcher remote update and protocol-4 local reconciliation, native goals/stop/resume per provider, native continuation without an extra prompt, Connect device approval/revocation and older-client refusal, Windows service login/logout and remote updates, power inhibition/release, and opt-in worktree/scratch/capture/log retention with ignored-file protection. |
| 0.1.6 workflows | Side-chat permission modes and idle Bring back, project pin/archive/unarchive across connected checkouts, local/merge commit review, optional 1Password resolution with missing/locked CLI failures, and server/agent priorities under pressure. Test service protection/undo separately on a disposable Debian host. |
| 0.1.7 workflows | Parent-visible local/linked-child approvals reach the correct request; copied thread links open only for authorized recipients; one-time schedules respect offsets and do not repeat; usage filters apply before model mapping per environment; model/effort markers match changes; tagged-thread hiding does not stop work. Test managed-policy defaults/locks, cap enforcement, invalid-policy startup refusal and loaded-policy freshness on disposable hosts. Test direct preview-open targets only when exposed. |
| 0.1.8 workflows | Verify `/clear` resets provider context while retaining visible history, and Restart agent session reloads guidance without that reset. Check inherited first-reply side-chat settings, fresh-session schedules and two-save task moves, existing schedule migration/run history, private secret-card/reference/file delivery with synthetic secrets and failure/cancellation paths, API generator routing/billing consent, HTML file input, delayed child-result wakeups and actual model reporting. Check `service.env` precedence, custom base-dir retention, offline Reclaim/disk refusal, and opt-in `stopOnSettle` with automatic settlement. Qualify outside-agent wizard grants/revocation and matching mobile/desktop clients separately. |
| 0.1.9 workflows | Verify Connect account approval, environment-local code/browser fallback, selected grants and revocation. Check ordinary send during uploads plus failure/reload recovery and question/approval attachment blocking. Verify Claude MCP session grants and fresh-session behavior, OpenCode 2.2.6+ goal status/pause/resume/clear and cross-client synchronization, anchored PR links, an explicitly requested GitLab revert, background command results and screen-reader announcements. Qualify provider status checks without mise downloads and safe default-branch PR creation separately. |
| Project promotion and release tracks | Promote a stopped No project folder in place; retain its files, all associated threads and schedules, then initialize Git. Exercise a deliberate Stable/Nightly switch on disposable installations, including offline/unsupported machines, incompatible or unreadable databases, and an incomplete switch whose requested track differs from its running version. Preserve database compatibility refusals. |
| Delegation | Same-provider and cross-provider child results, explicit model/options, fresh review rounds, async wake, nested completion state, pending question, cancellation, and restart interruption without duplicated work. |
| Linked environments | On deliberately linked disposable peers, verify policy restrictions and older peers' Labs settings, server reachability/trust, read-only and narrower-mode denials, repository matching, missing/ambiguous project selection, remote result/restart/cancel, rejected worktree isolation/attachments, thread links, launch retry deduplication, expiry and peer revocation. Confirm forgetting a link does not claim to stop remote edits. |
| Workspace/context | Child worktree starts from committed local base; blocking setup completes before the first turn, while async setup is checked before dependent work. Uncommitted edits stay in parent. Explicit launch/handoff binding works, historical context stays distinguishable from native tool state, and cleanup/settle actions preserve unrelated work. |
| Queues and limits | Queue order and attachments survive restart, queue awaits user resume, steering reaches the intended turn, auto-continuation is controlled, and usage-limit/reset recovery does not duplicate edits. |
| Scheduling | Interval and server-time fixed schedules, current-thread and requested fresh-thread binding, one-thread fresh sessions, safe model/options, unified update/pause/resume/delete, UI and MCP run-now results/permission denials, and restart recovery. Confirm bound runs follow current thread settings and MCP-created unbound runs resolve the primary remote's default branch with `main`/`master` fallbacks, using stored task settings until bound. Check local-only and nonstandard-default repositories too. For webhooks, signature rejection, private secret entry, filters, replay/coalescing and missing keys, stale deliveries, and caller/Connect URL eligibility. |
| PR workflow | Link all stack layers, receive checks/comment/conflict wakeups without polling, unwatch on handoff, and read review-guide results/staleness. Do not merge as a side effect of monitoring. |
| Client and gateway | Update/reboot readiness, direct/private and Connect access, gateway TLS, preview attachment and recording transfer, and optional offline webhook storage only when deliberately selected. |
| Visual and outside-agent workflows | T3 Chrome cold-start/host diagnostics, narrow/light/dark HTML preview and local image embedding, readable text, private file secret delivery/expiry, deliberate OAuth grant/revocation, and opt-in device alerts. Record any browser validation gap separately from successful HTML publication. |

Retain the overall status in [release qualification](../release-qualification.md).
Native mobile/device SDK provisioning remains a [deferred plan](../plans/mobile-agent-support.md).

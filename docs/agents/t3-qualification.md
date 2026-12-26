# Release compatibility and qualification

[Documentation index](t3-code.md)

## Stable feature baseline

The stable baseline is **0.1.18** on GitHub, npm, AUR and WinGet. See
[what has been checked](#verified-baseline), and check the installed desktop
version separately. This release retains Orchestrator V2 and service launcher
protocol 4, with support for protocol 3 launchers during remote updates. It
refuses an update from the app while an
[old launcher](../../common/agent_skills/basaltwater-t3code/references/updates.md#old-running-launcher)
is still running. Use compatible V2 releases for the server and its desktop and
mobile clients.
[Upstream release notes](https://github.com/pingdotgg/t3code/releases/tag/v0.1.18)

The Basaltwater v2.0.0 qualification starts with fresh T3 installations and
existing Orchestrator V2 installations. See the
[transitional release's recovery guide](https://github.com/bluehexagons/basaltwater/blob/v2.0.0-rc.7/docs/agents/t3-service.md#orchestration-v2-thread-migration)
for legacy T3 state.

The release's recommended provider versions are Codex **0.159+**, Claude Code
**2.1.301+**, OpenCode 2 **2.0.18+**, and Pi **1.0+**.
The [provider compatibility manifest](https://github.com/pingdotgg/t3code/blob/v0.1.18/apps/server/src/provider/model-manifest.json)
also marks Codex 0.156+, Claude Code 2.1.280+ and Pi 0.84.3+ supported; distinguish recommended
versions from minimum support. Inspect **Settings → Providers** for the selected account,
binary, version, and readiness. Setup manages only selected Basaltwater
providers; T3's additional GitHub Copilot, Pi, Muse Code, Grok Build, and ACP
Registry choices do not imply that Basaltwater installed, authenticated, or qualified them.
Antigravity recommends **1.5.22 to below 2**. The manifest marks
Antigravity versions below **1.5.1** broken. The bundled Codex chat default
is `gpt-6.3-astra`, which requires Codex **0.177.3+**. Claude Opus and Sonnet
5.6 require Claude Code **2.1.354+**. T3 0.1.18 bundles both and makes Opus 5.6
the Claude chat default, so update an older Claude Code before starting new
threads. Check the selected instance's live catalog before requesting any of
these models.

See [model selection](agent-subagents.md) for Standard service and context
guidance.

### Agent workflow integration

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
uses the stable 2.x channel with a private recovery copy. Check context
settings, T3 discovery and a supervised model turn separately.
Use at least OpenCode **2.2.6** for native goals and other OpenCode 2 workflows.
This is the first release with the fix for CVE-2026-154438 and the minimum
accepted by native Windows setup and its doctor. The managed Linux installer
already requires **2.5.1** or later in the stable 2.x channel.
[OpenCode security advisory](https://github.com/anomalyco/opencode/security/advisories/GHSA-6rrh-crf8-pfvx)

T3 owns its agent cgroup/resource priorities and supported keep-awake behavior.
On Linux all agents and their builds share one memory limit. T3 sets it from the
VM's RAM at each start and reports it in `boot-service.log` as `Agent scopes are
on`. With swap, agents slow down at the larger of half the RAM or RAM minus 6 GB,
and are killed at the larger of three quarters or RAM minus 4 GB. Files that
agents leave in a memory-backed `/tmp` count toward it. See how to
[check for throttling](../../common/agent_skills/basaltwater-vm-triage/references/diagnostics.md#pressure-and-exits).
For deliberate Debian memory protection, use upstream `t3 service protect`
only within an authorized host-tuning operation; it may require sudo and a
service restart. It targets the upstream service, not CachyOS's separate web
unit or desktop. See [upstream service protection](https://github.com/pingdotgg/t3code/blob/v0.1.18/docs/user/background-service.md#keep-the-server-responsive-under-memory-pressure-linux).

Native Windows 0.1.10 adds an upstream background service. Basaltwater continues
to manage the packaged desktop; read the [platform boundary](../../common/agent_skills/basaltwater-project-development/references/t3-platforms.md#windows-background-service)
before a deliberate migration. Setup does not create a second service.

Refresh delivers shared skills through each platform's existing bundles.
Updating this repository does not refresh other machines or reload an active
provider session. Outside setup, finish the current turn and use **Restart
agent session** to reload one thread without restarting the whole server.

### Verified baseline

- **Linux runtime.** Disposable Debian checks covered fresh 0.1.17 startup,
  advance download and deferred restart, missing launcher selection state,
  and upgrade from 0.1.16 with a symlinked V2 database. Preflight accepted
  protocols 3 and 4. SQLite reached migration 164 and passed its integrity
  check. The older version refused the migrated database. The installed
  helper issued all 16 browser-session permissions and refused link reuse.
  The CachyOS staging and database checks ran on Linux. On 0.1.18 a fresh
  server started and created its database at migration 185. Preflight accepted
  protocols 3 and 4 through a symlink. A managed Debian VM updated to 0.1.18
  passes doctor, with launcher and server on the same version. Pairing,
  managed service recovery, and native workstation activation still need
  qualification on 0.1.18.
- **Service recovery.** Disposable checks exercised WAL data behind a
  symlinked V2 database and confirmed that an older runtime stays stopped
  after a failed update if it cannot read the migrated database. Native
  authentication and Connect CLI queries can migrate offline state.
  A separate Debian amd64 fixture used the native `t3 serve` binaries on
  loopback. T3 0.1.18 migrated a copy of a 0.1.17 V2 database from migration
  164 to 185. T3 0.1.17 rejected the migrated copy and started from the
  restored pre-upgrade copy. Both database versions passed SQLite integrity.
  Basaltwater checks the matching running version before its advisory
  Connect probe or one-time pairing operation.
  [Runtime updates and recovery](t3-service.md#runtime-updates-and-recovery)
- **Providers.** A managed Debian VM passed 0.1.16 local readiness and a
  Codex turn. An attended CachyOS session on T3 0.1.17, Claude Code 2.1.354
  and Opus 5.6 loaded the repository instructions and all 13 installed
  skills, then completed edits, tests and Git publication in Full access.
  A Debian session on 0.1.18 with Opus 5.6 also completed edits, tests and
  Git publication. Supervised
  approve and deny, billing, cancellation and a new session after refresh
  still need checks. Managed OpenCode 2.6.1 resolved a model catalog on
  disposable Debian. Existing-database migration and authenticated OpenCode
  turns remain open.
- **Workflows and previews.** Disposable tests covered workflow start
  deduplication, saved questions and queue recovery, bounded pools and
  maintenance detection of active steps. Earlier tests covered an
  authenticated loopback preview tunnel, its disabled state, and committed
  sparse worktree setup. Native clients and real application workflows
  still need their own checks.

Use the [upstream release history](https://github.com/pingdotgg/t3code/releases)
for version-by-version changes.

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

Refresh the owning platform, then verify the running service and client
versions. On Debian use the [managed refresh](../reference/command-line.md#refresh-this-machine).
Native [Windows](../workstations/windows-tool-selection.md#review-selections-from-a-checkout)
and [WSL](../workstations/windows-wsl.md#manage-and-recover) refresh the
client and Basaltwater source separately.

Run these checks on disposable systems at the exact release candidate.
Record the provider executable/version, selected model, runtime and
permission mode, owning environment, observed result and any blocker.

| Case | Required evidence |
| --- | --- |
| Runtime and recovery | Fresh setup, V2-to-V2 update, deferred activation, service restart/reboot, symlinked database and WAL recovery, and downgrade refusal. On platforms offering both tracks, verify a deliberate Stable/Nightly switch and a recoverable incompatible or incomplete switch. |
| Provider access | Authenticated provider turn and terminal after refresh, scoped MCP import and sign-in, consent-bound usage history, and approved/denied requests under supervised access. Qualify OpenCode 2 migration separately. |
| Pairing and clients | Matching client versions, Connect approval/cancellation/revocation, policy denial, direct access during a relay outage and automatic/explicit transport selection. Exercise local, direct peer and managed HTTPS preview and attachment paths independently. |
| Delegation | Same- and cross-provider children with explicit options, question/approval routing, delayed completion, restart and cancellation. Check tracked and discovered repositories, actual worktree base, committed layouts, setup permissions and preservation of unrelated edits. |
| Linked environments and thread state | Verify narrowing of caller/peer grants, route denial, retry deduplication, revocation and recovery. Move project and No project threads with files, branches, submodules and LFS pointers, then inspect work left behind. Exercise native stop/resume, queued turns and safe cleanup. |
| Schedules and workflows | Verify bound and unbound workspace selection, time and interval triggers, manual dispatch, gate pass/fail/timeout, webhook signatures and replay, workflow pools, persisted questions and recovery without duplicate steps. |
| Source control | Exercise tracker scope, per-owner/repository GitHub account selection, PR links and watches, review holds, check wakeups, and accurate workflow subject lookup. |
| Visual and outside-agent workflows | Verify browser launch and terminal link routing with default and custom `BROWSER`, preview/recording transfer, HTML file access under the selected permissions, private secret expiry, outside-agent grant/revocation and opt-in device alerts. |

Retain the overall status in [release qualification](../release-qualification.md).
Native mobile/device SDK provisioning remains a [deferred plan](../plans/mobile-agent-support.md).

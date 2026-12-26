# Git, providers, and readiness

[Documentation index](t3-code.md)

## Git and provider behavior

### Current provider and thread workflows

Managed Debian headless setup exposes `~/.local/bin/t3`, linked to the stable
wrapper that follows the service's selected runtime after updates. Setup
preserves an existing command at that path; the managed wrapper is also
available as `~/.local/bin/basaltwater-t3code-pairing-provider`. Use
`t3 --version` to check which runtime the shell invokes.

Stable 0.1.2 adds `t3 thread` commands for scripts on the environment host.
`t3 thread list --json` and `t3 thread show THREAD_ID` inspect existing work;
`start` creates an ordinary thread and `send` queues a message without
interrupting a running turn. `--wait` exits 2 when an answer is needed in the
app. From 0.1.18, `send --fresh` starts a new provider session in the same
thread, and `settle` and `unsettle` move a thread out of the active list and
back. Use native `delegate_task` for child work inside a T3 session and keep
top-level thread creation within the user's requested scope. See the
[upstream host CLI guide](https://github.com/pingdotgg/t3code/blob/v0.1.18/docs/user/outside-agents.md#scripts-on-the-host).

Managed setup refreshes reload selected provider configuration and skills. On
CachyOS desktop, a detached user worker gracefully sends SIGTERM to a running
same-user `t3code-bin` app, waits for exit, then relaunches the packaged app
with its original environment and persistent arguments, excluding consumed
`t3code:` startup links so refresh does not repeat pairing or create a thread.
It does not force-kill; if the app
was stopped, it starts when a graphical session is available; otherwise KDE
login autostart remains available. Check
the worker's printed `journalctl --user` unit if it fails; queueing is not proof
of readiness. Verify an authenticated provider turn and terminal.

Saved T3 threads can continue on their next message. Automatic continuation of
an interrupted active turn depends on the existing **Continue threads after
server update** setting. Persistent queued turns still need user Resume, and
approvals may not survive. Standalone provider CLIs cannot be safely restarted
by setup: finish and exit them, then resume manually. For a single thread or
context-only override, use native **Restart agent session** or a launch override
without restarting the shared T3 service.

Use the **Update all** control at the bottom of T3's sidebar for a requested
bulk update across connected environments. It updates outdated providers,
servers, and the desktop app on their selected release tracks. Stable 0.1.5's
desktop **Settings → About → Update track** separately switches connected
installations between Stable and Nightly, with per-machine skips and database
compatibility checks. A requested track can remain recorded after an incomplete
switch; inspect the running version too. Preserve compatibility blocks rather
than forcing a downgrade or changing migration records. Basaltwater setup
continues to target stable. See the
[track-switch guide](https://github.com/pingdotgg/t3code/blob/v0.1.5/docs/user/updating.md#switch-between-stable-and-nightly).
For one provider on one VM, use its **Settings → Providers** update control.
For a Basaltwater-managed terminal agent, use
`basaltw agent update HOST USER --tool TOOL`. After a T3 provider update, run
Basaltwater's doctor and record readiness; its updater records and rollback
backups are created only by its own update flow. See the upstream
[provider update guide](https://github.com/pingdotgg/t3code/blob/v0.1.0/docs/user/updating.md#update-providers)
and [release notes](https://github.com/pingdotgg/t3code/releases/tag/v0.1.0)
for the global update action.

T3 asks before reading each provider's local usage history. Review **Show in
Usage** for each provider in **Settings → Providers** on the owning environment.
Before 0.1.18 this was **Usage access**. Some account matching and quota features
also need this consent. Setup preserves the owner's choice. On the server,
`t3 usage limits`, `t3 usage tokens` and `t3 usage cost` print the same data as
JSON. They never refresh a provider or spend a reset credit.
[Usage and the CLI](https://github.com/pingdotgg/t3code/blob/v0.1.18/docs/user/usage.md#read-usage-from-the-cli)

**No project** threads use individual folders under `~/.t3/scratch` on the
managed Debian service. T3's enabled native retention can remove projectless
folders; without a Git repository their files may have no recovery. The host doctor
includes their size as `agent_storage.size_bytes.t3_scratch`; automatic cache
maintenance preserves them. CachyOS web installations use the `scratch` folder
under their isolated T3 data directory. Stable 0.1.5 adds **Turn into project**
to a projectless thread's menu. Finish or stop all threads using that folder
first. Promotion registers the existing folder in place and moves its threads
and their scheduled tasks into the project; it does not move files or initialize
Git. Use **Initialize Git** before branch/worktree controls. A promoted folder
remains user project data even though it is still under `scratch`. T3 hides
projectless threads when its data directory is inside a Git checkout. See the
[projectless thread guide](https://github.com/pingdotgg/t3code/blob/v0.1.5/docs/user/thread-sidebar.md#start-without-a-project).

Follow the active T3 session's PR-linking and watch instructions, including for
PRs created through `gh` and each layer of a stack.

### Provider sign-in

- **OpenCode.** See [Zen, free models and Go](#opencode-through-t3) for
  provider discovery, account checks and an attended test.
- **Claude Code.** Follow [Claude Code through T3](#claude-code-through-t3)
  for setup, account selection and an attended check.
- **Antigravity.** Follow [Gemini through Antigravity](#gemini-through-antigravity)
  to select the runtime, sign in with Google and check skill discovery.
- **Grok Build.** T3 0.1.14 uses its bundled Cursor SDK and retains the
  `cursor` provider ID for existing SDK configurations. Legacy Grok Build ACP
  threads remain readable. To continue one, select a supported provider and
  start a new provider session with the conversation context. Grok Build
  instances use their own T3 sign-in or `CURSOR_API_KEY`.
  [Upstream Grok Build guide](https://github.com/pingdotgg/t3code/blob/v0.1.14/docs/user/providers-grok.md)
- **GitHub Copilot.** T3 0.1.18 has its own provider, off by default.
  Basaltwater does not install or manage it. Install the CLI as the service
  user with `npm install -g @github/copilot`, then enable it in **Settings →
  Providers**. It uses the server's `gh` login unless you sign in separately, so
  check which GitHub account pays for its requests. A server without a keychain
  can only save a separate login unencrypted in `~/.copilot/config.json`. T3
  asks first. Decline to keep using `gh`. Copilot agents added from the ACP
  Registry keep working but do not share threads with the new provider.
  [GitHub Copilot guide](https://github.com/pingdotgg/t3code/blob/v0.1.18/docs/user/providers-copilot.md)
- **MCP sign-in in Codex and Claude.** With T3 0.1.12, an affected thread
  can offer **Sign in** for an MCP server configured on its provider
  instance. Confirm the selected instance and account before approving.
  On a remote host, the callback page might not load in the user's browser.
  Paste its address privately into T3's **Finish sign-in** field. The flow
  requires permission to manage providers and reconnects the MCP server on
  that provider instance. [Codex MCP sign-in](https://github.com/pingdotgg/t3code/blob/v0.1.12/docs/user/providers-codex.md#sign-in-to-an-mcp-server)
  · [Claude MCP sign-in](https://github.com/pingdotgg/t3code/blob/v0.1.12/docs/user/providers-claude.md#sign-in-to-an-mcp-server)

### OpenCode through T3

Keep the existing flags and include `--opencode` on the full Linux setup
command. `agent_code_vm` includes T3. Finish active turns before a refresh.
Close OpenCode and wait for T3's helper to exit. Full setup moves the
managed CLI to stable 2.x and retires the previous owned context hook; see
[context defaults](agent-context-cost.md#managed-defaults). Read the
[upgrade and recovery steps](../reference/cli-setup-services.md#opencode-upgrade)
before switching. OpenCode converts its database on first use.

1. Run `basaltw agent doctor HOST USER --tool opencode --capability t3code`
   from the controller. On the project environment open **Settings → Providers
   → OpenCode**, enable the instance and leave **Server URL** empty for
   T3's local server. If discovery fails, compare the executable and version
   with the doctor result. Check any custom **Command** or environment variables.
2. On the target as the service user, inspect `opencode auth list --standalone`
   and `opencode models --standalone`. Free models can appear without a key.
   To sign in through a browser, run
   `opencode auth login opencode --method device --standalone` and approve
   the matching code. An expired key can block even free models. Use
   `opencode auth logout opencode --standalone` to select and remove the
   expired credential before reconnecting. For Go, look for
   `opencode-go/` in the catalog after subscribing. The controller's
   `agent auth login` command handles Codex.
3. Choose **Refresh provider status** in T3 (**Refresh models** on mobile).
   Reopen the project model picker. If the list stays stale, let the local
   helper sit idle for 30 seconds and refresh again. Check project settings
   for disabled providers. An external OpenCode server uses its own
   configuration and credentials.
4. In a disposable project start a **Supervised** OpenCode thread. Choose
   `opencode/<model>` for Zen or `opencode-go/<model>` for a Go subscription.
   For a free test, confirm the exact model in the
   [current free list](https://opencode.ai/docs/console/models/#free-models).
   Check data retention before sharing project context. Ask for a short
   reply, then ask it to read the `basaltwater-t3code` skill. Check the
   actual tool result and try a follow-up in the same thread.

A free-tier client restriction on the first message means the request
reached the provider. Check the selected route and current eligibility.
Reinstalling T3 or copying another key cannot establish access. Keep any
switch to a paid model or [Go plan](https://opencode.ai/docs/console/go/)
explicit. [T3 OpenCode guide](https://github.com/pingdotgg/t3code/blob/v0.1.16/docs/user/providers-opencode.md)

### Claude Code through T3

Add `--claude` to the full Linux setup command, keeping the existing
providers and access options. On native Windows, use `-Claude` with the
PowerShell installer or `basaltw refresh --claude` on a current installation.
`agent_code_vm` already includes T3.
No credential import or experimental task flag is needed. Finish active
turns before setup refreshes the service.

**Before sign-in** run
`basaltw agent doctor HOST USER --tool claude --capability t3code`
from the Linux controller or omit `HOST USER` on the Linux target.
Run `basaltw doctor` and `basaltw doctor --skills` on native Windows. Check the
[native login state](agent-authentication.md#claude-code-before-sign-in)
separately. Open **Settings → Providers → Claude Code** on the project
environment. Compare the executable and version and refresh provider status.
A healthy installation can list models while still requiring sign-in.
Stop here for a check without sending a prompt.

Use the default config directory for Basaltwater's `~/.claude/settings.json`
and `~/.claude/skills`. A custom `CLAUDE_CONFIG_DIR` has its own login,
settings and skills. Match it in any terminal checks. Compare the
[installed skill inventory](agent-skill-access.md#linux-inventory) with the
selected instance. In T3 0.1.16 the config directory wins over a same-name
project skill in the Claude picker.

**With the account holder present**

1. In T3 0.1.16, sign in with **Claude subscription** or **Anthropic Console**
   as intended. For **Another device**, return the code only to the T3
   sign-in prompt. Alternatively run `claude auth login` as the target user.
   Both paths use Claude Code's native login on that environment.
2. Run `basaltw agent auth status HOST USER --tool claude` from the
   controller. It lists instance variables, launch arguments, config
   directories, service files and settings that can replace the login, by
   name only. In a terminal on the target run `claude auth status --text`
   and check the account and billing with `/status` inside `claude`.
   Keep account details private.
3. Start a fresh **Supervised** Claude thread in a disposable project.
   Use `$` to select `basaltwater-t3code` and ask Claude to read its
   operations reference. Approve one test file creation and deny another.
   Check the actual files and tool results.

[T3 Claude provider](https://github.com/pingdotgg/t3code/blob/v0.1.16/docs/user/providers-claude.md)
· [Attended terminal checks](agent-authentication.md#claude-code-attended-testing)

### Gemini through Antigravity

Select `--antigravity` on the full Linux setup command. On native Windows,
use `-Antigravity` with the PowerShell installer or
`basaltw refresh --antigravity` on a current installation. Keep your other
provider selections.
`agent_code_vm` already includes T3. Setup installs the
[standalone CLI](agent-authentication.md#antigravity-cli) and refreshes the
[platform's skills](agent-skill-catalog.md) in the provider account's
`~/.gemini/config/skills`. This works with Antigravity as the only provider.
Setup preserves personal skills and a personal `skills.json`. Enabling
the provider only in T3 leaves Basaltwater's setup selection unchanged.

1. After remote setup, run `basaltw agent doctor HOST USER --tool antigravity --capability t3code`
   from the controller if you selected the standalone CLI, and
   `basaltw agent auth status HOST USER --tool antigravity` to inspect
   environment, config, admin-settings, BYOK-file, or T3 instance overrides by
   name and path. On native Windows, run `basaltw doctor` and
   `basaltw doctor --skills`.
2. In **Settings → Providers**, choose the project environment, enable
   **Antigravity** and check the executable. T3 0.1.16 prefers `agy` 1.5.1+
   on the service's `PATH` (1.5.22+ recommended, and required for `agy usage`
   in **Usage → Limits**). Without a compatible `PATH` binary it offers a
   shared managed runtime under `~/.t3/tools/antigravity-acp` (requiring
   1.25+ GiB free disk space). T3 downloads updates for its managed runtime.
   For `PATH` installs that resolve to a writable native `~/.local/bin/agy`
   or `%LOCALAPPDATA%\agy\bin\agy.exe`, T3 runs `agy update` with
   `AGY_CLI_DISABLE_AUTO_UPDATE` unset. Use the original installation method
   for package-managed, wrapped, read-only, or custom-path installs. T3 also
   needs Node.js on its `PATH` for Antigravity sign-in and verification helpers.
3. Choose **Sign-in method** in the instance settings: **Google account**
   (`oauth-personal`), **Gemini Enterprise** (`oauth-business`, with GCP
   project and location), **Gemini API key** (`gemini-api-key`, no browser), or
   **Agent Platform / Vertex AI** (`agent-platform`, API key or GCP project and
   location with ADC). API keys are stored outside `settings.json`, and T3
   strips ambient `GEMINI_API_KEY` and Google auth variables when spawning the
   runtime. For **Google account**, click **Sign in** with the account that
   owns the plan and enter any completion code (or full URL) only in the
   originating T3 client. T3 sign-in is separate from terminal login: each
   instance uses its own `GEMINI_HOME`, sets `AGY_ACP_FORCE_FILE_STORAGE=1`,
   and for `oauth-personal` supplies a placeholder `SSH_CONNECTION` when unset
   so profiles do not share one OS keyring entry. Wait for the Gemini models to
   appear, then verify a turn in a new Supervised thread.

T3 isolates each instance's `GEMINI_HOME` under
`~/.t3/userdata/providers/antigravity/`. On Unix it symlinks `~/.gemini/AGENTS.md`,
`~/.gemini/GEMINI.md`, `~/.gemini/config/skills.json`,
`~/.gemini/config/mcp_config.json`, `~/.gemini/config/skills`, and
`~/.gemini/antigravity-cli/skills` into the profile (on Windows it creates
directory junctions for the two skill folders and copies the four config
files). It does not link `~/.gemini/config/hooks.json` or
`~/.gemini/antigravity-cli/settings.json`. On Linux, T3 0.1.18 no longer
links `skills.json` or the skill folders. It writes a `skills.json` in the
profile that lists both folders and inherits your own manifest if you have one.

- **Rules**. Use `~/.gemini/AGENTS.md` or `~/.gemini/GEMINI.md` for global
  rules shared with T3. The global rule files and folders under
  `~/.gemini/config` stay outside T3's shared rules. Use the repository's
  `AGENTS.md` or `.agents/rules/` for project rules.
  [T3 profile setup](https://github.com/pingdotgg/t3code/blob/v0.1.16/apps/server/src/provider/antigravityAuthSupport.ts#L286-L317)
- **Skill manifests**: `basaltw agent manifest . --capability skills --json`
  reports `antigravity_manifest_present` for `~/.gemini/config/skills.json`.
  Setup removes the one an earlier Basaltwater generated. Trim a personal one if it shadows
  `~/.gemini/config/skills`; see [Antigravity skill manifest](agent-skill-access.md#antigravity-skill-manifest).
- **Workspace directories**: Antigravity creates empty untracked
  `.gemini/skills` and `.agents/skills` directories in workspaces on start.
- **Global MCP servers**: Servers listed in `~/.gemini/config/mcp_config.json`
  add up to 10 seconds of startup wait per new session. While that file lists
  servers, Antigravity does not generate thread titles or commit messages, and
  T3 falls back to another ready provider when available.

For an existing installation, rerun setup from updated source with
Antigravity selected. No additional flag or skill manifest is needed.

Check the skill list in a fresh Antigravity session. To test access, ask
Gemini to read the installed T3 skill and identify the standalone diagnostic
command in its operations reference. See the [signed-in Debian check](../plans/antigravity-integration.md#signed-in-t3-check).

To check Supervised approvals, use a disposable directory. Approve one
file creation and deny a second with a different name. Inspect both tool
results and confirm that only the approved file exists. T3 can mark a turn
complete even when the requested edit was denied.

If the models load but the first message requests Google verification,
use the verification action on that turn and retry it. Keep the link
private. T3 can receive [a separate Google verification challenge](https://github.com/pingdotgg/t3code/pull/41210)
after sign-in succeeds.

[T3 Antigravity provider](https://github.com/pingdotgg/t3code/blob/v0.1.16/docs/user/providers-antigravity.md)
· [Skill discovery](https://github.com/pingdotgg/t3code/blob/v0.1.16/apps/server/src/provider/Drivers/AntigravitySkills.ts)
· [Google Antigravity terms](https://antigravity.google/terms/)

### T3-managed MCP servers

Use **Settings → Tools** on the owning environment to import, add and sign in to
MCP servers. T3 stores imported server definitions separately from provider
configuration. Imported OAuth servers need a new sign-in. Use the private
credential prompt or a reference to an environment variable available to
the T3 service. Keep credentials out of project files and `settings.json`.

From 0.1.18 the MCP gateway is always on. It holds the sign-in for these
servers and starts command servers when a session first uses them. Turn on
**Start with every session** for one that must watch files or hold a port open.
A server that stays in an agent's own configuration starts and signs in as
before. To turn the gateway off, set `mcpGateway` to `false` in the
[managed policy](https://github.com/pingdotgg/t3code/blob/v0.1.18/docs/user/managed-policy.md#other-capabilities).

Review the scope before adding a server. Environment defaults apply across
supported agents, and a project override can add or disable a server only
for that project. In 0.1.15, the Tools table shows discovered configurations
from other projects after an import, including entries with distinct
arguments. Review the chosen thread's tools and skills after a session
restart. Basaltwater setup leaves these servers alone and manages its own skill
files and provider configuration through the existing paths.
[Basaltwater permissions guide](agent-security.md)
· [Tagged T3 Tools guide](https://github.com/pingdotgg/t3code/blob/v0.1.18/docs/user/tools.md)

### Native mobile device workflows

T3 also offers a Device panel and `device_*` tools for native mobile testing.
Basaltwater does not provision their SDKs, emulators, or simulator hosts and
does not enable agent device access during setup. Existing `--device-pairing`
enrolls T3 clients; it does not grant simulator control. See the
[mobile support plan](../plans/mobile-agent-support.md) and the
[upstream device workflow](https://github.com/pingdotgg/t3code/blob/v0.1.14/docs/user/devices.md)
for ownership and prerequisites. Simlock pools are opt-in. The operator owns
their gateway, workers, leases, and credentials. Returning a simulator or
emulator wipes it. Enrolled physical devices can retain accounts, files,
settings, and app data between leases.

### Server-side Git checks

T3 Code runs as the target user. Git identity, GitHub CLI credentials, provider
credentials, repositories, and the workspace therefore stay in that user's
home and configured workspace.

Useful checks:

```bash
basaltw agent doctor --capability t3code --capability host
gh --version
gh auth status
git config --global --get user.name
git config --global --get user.email
git config --global --get init.defaultBranch
basaltw agent support-bundle
```

Basaltwater configures `main` as the default for newly initialized repositories
unless the target user already selected another global default. This matters
for T3's branch controls: an unborn repository has only a symbolic branch name
and no branch ref until its first commit. To correct an existing unborn
repository initialized as `master`, run `git branch -m main`. Using
`git branch main` invokes branch creation instead and fails because there is no
commit to reference. Additional branches can be created or selected normally
after the initial commit.

The doctor's `healthy` result covers T3 service readiness, not successful
provider requests. Missing Git author identity, GitHub authentication, or a
Git credential helper is reported separately as an integration warning; an
installed but unselected `gh` does not make T3 unhealthy. JSON retains these
observations in `checks` and identifies the mandatory service checks in
`required_checks`. Use `agent doctor --tool gh` to check GitHub credentials
directly. The doctor does not send a model prompt or establish that a previous
provider timeout was resolved by running diagnostics.

Native forge account detection is managed in T3. In the affected environment,
open **Settings → Source control & issues** and choose **Rescan** after signing
in. GitHub detection can use a saved token, `GH_TOKEN` in the T3 service
environment, or a login in GitHub CLI 2.81.0 or newer. Check the installed
version as the T3 service user when using a manually managed `gh`. When Debian
setup selects both GitHub CLI and the T3 web interface, it upgrades older `gh`
packages through GitHub's apt repository and preserves manually installed
executables.
The GitHub CLI setup step fails if apt cannot supply a compatible version.
Check package holds and pinning in that case.
A Git HTTPS helper or SSH key is still needed when the repository's Git
transport requires it. See
[T3 account setup](https://github.com/pingdotgg/t3code/blob/v0.1.11/docs/user/source-control.md#connect-an-account).

### Provider status timeouts

`Timed out while checking Codex app-server provider status.` means the T3
provider probe did not complete; it does not establish that credentials are
invalid. After setup finishes and the host is idle, refresh provider status in
**Settings → Providers** and retry in T3. A successful Codex CLI request does
not validate T3's separate app-server probe. If it continues to time out,
record T3 and Codex versions, collect the doctor result, and inspect a redacted
service-log excerpt. Host contention is one possible trigger, not a diagnosis.
Do not replace credentials, delete T3 state, or restart active sessions solely
because a provider status probe timed out.

### Doctor checks and repairs

The doctor validates the upstream service-state protocol and selected immutable
runtime, required native terminal module, active and boot-enabled user service,
HTTP 200 endpoint, pairing helper, Git identity, and managed agent skill. Its
local endpoint checks support IPv4 and IPv6 loopback binds; wildcard listeners
are checked through the corresponding loopback address. HTTP errors do not count
as successful startup checks. Add `--fix` to rebuild an incomplete npm-backed
native runtime, repair GitHub's credential helper, enable the service for future
boots, or restart an inactive user service. The separate
host capability reports memory, swap, filesystem and agent-storage headroom,
T3 cgroup usage, recurring maintenance state, and pending reboots. Capacity
warnings do not make an otherwise healthy service fail; critical disk pressure
and recorded maintenance failures do.

T3 0.1.14 surfaces memory, disk, and machine load warnings in the client.
Check the named environment with Basaltwater's host doctor for swap,
filesystem, and maintenance details.
[Upstream host diagnostics](https://github.com/pingdotgg/t3code/blob/v0.1.14/docs/user/background-service.md#keep-the-server-responsive-under-memory-pressure-linux)

Swap occupancy alone is not a pressure warning: idle swapped pages can remain
while plenty of RAM is available. When swap is configured, the host doctor
samples Linux swap-in/out counters for one second and includes the page deltas
and sample duration in `memory.swap_activity`. It warns about observed swap
I/O, unavailable activity measurements when swap is in use, and available RAM
below 512 MiB (including zero). An idle sample is only a point-in-time result;
repeat the check under normal workload before deciding to increase VM memory.
The doctor does not clear swap or change kernel tuning.

## Related documentation

- [Device pairing](../services/device-pairing.md)
- [Agent browser automation](browser-automation.md)
- [Client CA trust](../services/client-ca-trust.md)
- [Managed agent workflow skills](agent-skills.md)
- [Agentic coding security](agent-security.md)
- [Command-line reference](../reference/command-line.md)
- [Workstation and agent profiles](../workstations/workstations.md)

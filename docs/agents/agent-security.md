# Agentic coding security

Agent coding machines intentionally balance a useful learning environment with
defense against common prompt-injection, package, and repository attacks. They
are not a malware-analysis sandbox. Treat the VM boundary, its credentials,
and its network access as part of the security design.

## Default and optional postures

| Posture | Linux account | Codex session | Claude Code session | Intended use |
| --- | --- | --- | --- | --- |
| Default | Member of `sudo`; password required | Auto-reviewed requests, workspace write access, no default shell network access | Claude Code's own permission modes | Interactive development and learning |
| `--nopasswd` | Unrestricted `NOPASSWD:ALL` on a VM | Same Codex policy as default | Same as default | High-capability coding and manual administration |
| `--no-sudo` | No administrator groups, sudoers grants or polkit authorization. Optional reviewed operations | Same Codex policy as default | Same as default | [Integrated or standalone browser approvals](privilege-approvals.md) and administrator allowlists |
| `--harden-agent` | Removed from administrator, host-control, and root-equivalent supplementary groups | Workspace write access; no approval, web search, credential-path reads, active browser/computer features, plugins, or MCP servers | Managed permission rules only; sandboxed Bash without network; no bypass or auto mode, web tools, credential-path reads, unmanaged hooks, or MCP servers | Interactive evaluation of less-trusted code |
| `--harden-user` | `--harden-agent` plus locked password, mode-`0700` home, no sensitive system-data or device groups, no SSH forwarding/user rc, and no systemd lingering | Same hardened Codex boundary | Same hardened Claude Code boundary | Headless CI/CD and more restricted disposable evaluation |

`--nopasswd` cannot be combined with either hardened mode. Selecting it during
a patch exits a previously saved hardened posture; use `--no-nopasswd` to
remove it explicitly, while omitting either form preserves the saved choice.
`--harden-user` implies `--harden-agent` and cannot be combined with RDP because
XRDP needs an account password. Standard VM provisioning does not grant a
temporary passwordless rule. Key-only root SSH is the stable privileged setup
and recovery channel, while SSH password authentication remains disabled;
protect the authorized private key as a root credential.

The main web panel includes an approval engine and request queue by default,
using its existing login and preserving the selected Linux account posture.
Use `--no-privilege-broker` to opt out. Explicit `--privilege-broker` uses
the main panel login. Standalone `--approval-panel` has a separate password.
[Choose `--no-sudo`](privilege-approvals.md#change-direct-sudo-access) to
remove direct sudo independently of the panel. Reruns preserve this policy
without temporarily adding the account to `sudo`. Use `--sudo` to restore it.
Uploaded runtime code uses administrator-writable-only permissions even when
the controller checkout is group-writable; setup disables Python bytecode
writes so imported cache directories cannot weaken that boundary.

`--harden-agent` does not lock the login itself. SSH and an explicitly
configured desktop remain usable. `--harden-user` locks Unix password
authentication, including an account that previously had no password, rather
than expiring the account, so authorized-key SSH stays available. It also
disables SSH agent, TCP, Unix-socket, X11, and tunnel forwarding for that user
and prevents `~/.ssh/rc` execution. It disables systemd lingering too; an
explicitly selected T3 Code service enables lingering again because that
service requires a persistent user manager.

Basaltwater journals group removals and the original wider account settings in
`/var/lib/basaltwater/agent-user-security/UID.json` before changing them.
Use `--no-harden-user` to return to agent-only hardening, or combine it with
`--no-harden-agent` to restore all recorded settings. An omitted hardening
option preserves the saved posture during a patch. The root-owned mode-`0600`
state follows the numeric user identity, so a Basaltwater user rename does not
orphan the rollback information. If a recorded group is temporarily absent,
the journal retains it and a later setup rerun retries the restoration. An
explicit rollback restores a recorded passwordless state too, so use the
hardened posture or set a real password instead when password authentication
must remain unavailable.

## Codex enforcement

When Codex is selected, setup writes root-owned system defaults to:

```text
/etc/codex/config.toml
```

The default policy selects `on-request`, the `auto_review` reviewer, and the
`:workspace` permission profile. These are low-precedence defaults, not
restrictions: users and clients can still select full access, YOLO-like modes,
or another supported profile. T3 Code may continue to request its upstream
full-access default. This preserves an explicit user choice while making direct
Codex sessions safer by default. `--nopasswd` deliberately keeps this capable
standard policy: it does not install a requirements file or disable login
shells, web search, apps, plugins, MCP servers, or browser features. Shell
network access still begins outside the workspace boundary and can be requested
through the normal approval flow instead of being silently enabled.

Codex uses its client and model defaults for context compaction in both
security postures. See [Agent context budgets](agent-context.md)
for provider-specific thresholds and temporary or session-scoped user approval.

Standard defaults also expose the account-local `basaltwater-tasks` MCP server
with task creation, scheduling, and goal controls. This lets terminal and T3
Codex agents schedule authorized work without requiring project sandbox writes
to task storage. It runs as the provider account, has no privileged operation,
and does not itself launch a provider or scheduler. User configuration can
disable the server or restrict its tools; administrator-owned defaults remain
untouched. MCP permissions are separate from shell sandbox permissions. A
saved task must stay within its authorized scope, and additional schedules or
goal-limit extensions require explicit authority in an unattended prompt.
See [Agent tasks and goals](agent-tasks.md) for details and opt-out settings.

`--harden-agent` also writes `/etc/codex/requirements.toml` and selects `never`
within an basaltwater-defined workspace profile. That profile explicitly
disables command networking, so a user cannot re-enable it through the legacy
workspace network setting. In that mode there is no approval path to add
permissions. Live web search, login shells, apps and plugins, MCP servers,
native browser/computer use, app screenshots, remote control, and unmanaged
hooks are disallowed. The filesystem policy also denies common credential
locations such as Codex and other provider auth files, `.ssh`, `.gnupg`,
cloud/Kubernetes configuration, Git hosting credentials, password stores and
keyrings, package-registry credentials, container auth, `/run/secrets`, and
`.env` files. Package installation or another command that needs network
access should fail rather than gain it through automatic review.

As additional defense in depth, the hardened system default filters shell
environment variable names containing `KEY`, `SECRET`, or `TOKEN`. The current
Codex requirements schema does not make that environment setting an enforced
constraint, so do not inject sensitive environment variables into an
untrusted session and assume the filter is an isolation boundary.
Hardened setup also disables Codex's in-app updater; apply reviewed agent
updates deliberately with `basaltw agent update --tool codex`.

Hardened requirements are constraints, not warning preferences. Returning to
the default posture removes a Basaltwater-owned requirements file so all Codex
choices are available again. Administrator-owned defaults and requirements are
preserved in the default posture; hardened setup refuses to replace them, so
organization policy must be merged deliberately.

This policy covers Codex; [Claude Code enforcement](#claude-code-enforcement)
covers Claude Code, and [Antigravity](#antigravity) covers Antigravity's
current boundary. Other provider CLIs retain their provider-native
permission model. T3 collaborative preview remains a distinct client
capability, but hardened Codex sessions cannot load MCP servers from their
configuration.

## Claude Code enforcement

The default posture leaves Claude Code's own permission modes in place, so
users and T3 Code can select any mode Claude Code offers. When Claude Code is
selected, `--harden-agent` installs root-owned managed settings at:

```text
/etc/claude-code/managed-settings.d/90-basaltwater-hardened.json
```

Managed settings take precedence over user, project, local, and command-line
settings, and they also apply to the Agent SDK sessions that T3 Code starts.
The hardened file disables bypass-permissions and auto mode. Claude Code
starts a session that requests bypass permissions, such as T3 Code's full
access mode, in its default mode and refuses a later switch to it. The file
accepts only managed permission rules, hooks, and MCP servers, with an empty
MCP allowlist. It also denies WebFetch, WebSearch, Claude in Chrome, claude.ai
connectors, and Remote Control. Read and Edit deny rules cover the credential
locations listed for hardened Codex.

Bash runs in Claude Code's sandbox, and the hardened file removes the option
to retry a command outside it. Sandboxed commands run without an approval
prompt, have no network access, and cannot read the same credential
locations. Only managed settings can widen sandbox reads or allowed network
domains. Claude Code's built-in credential preset hides further common
credential stores. The whole-filesystem `.env` patterns apply to Claude's
file tools but not to the sandbox, because Linux sandboxes expand globs when a
session starts. Package installation or another command that needs the
network should fail.

The Linux sandbox needs `bubblewrap` and `socat`, so hardened setup installs
both and checks that the coding identity can create a sandbox. The policy
fails closed: Claude Code refuses to start rather than run commands outside
the sandbox. A failed check prints a warning during setup. Look for user
namespace restrictions when that happens. Hardened setup also disables Claude
Code's native auto-updater, so apply reviewed updates with
`basaltw agent update --tool claude`. The default posture keeps the vendor's
background updates. Hardened setup does not turn on OpenCode's automatic
updates and removes the setting if the default posture added it.

Plugins can still add skills, commands, and agents, but not hooks or MCP
servers. The policy sets no plugin-marketplace allowlist. Such an allowlist
would also stop Claude Code from loading the managed skills in
`~/.claude/skills`.

Returning to the default posture removes only the Basaltwater drop-in.
Administrator files stay in force in both postures:
`/etc/claude-code/managed-settings.json` and other drop-ins. Claude Code
merges drop-ins in name order, and a later file's value replaces an earlier
setting such as `sandbox.enabled`, so merge organization policy deliberately.
Server-managed settings from a Claude organization replace these files unless
they set `parentSettingsBehavior` to `"merge"`. Confirm the active policy with
`/status` when the account belongs to such an organization.

The policy also assumes a trusted launch environment.
`CLAUDE_CODE_MANAGED_SETTINGS_PATH` points Claude Code at another policy
folder, and the agent account can set variables in `~/.t3/service.env` or a
T3 instance. `basaltw agent auth status --tool claude` and
`basaltw agent doctor --tool claude` report that variable and other
[credential overrides](agent-authentication.md#claude-code-attended-testing)
by name. Treat any unexpected report on a hardened host as a policy bypass.

## Antigravity

Basaltwater does not install a local CLI permission-lockdown policy for
Antigravity under `--harden-agent`. Unlike Codex and Claude Code, Antigravity
has no published local managed-settings file for locking down CLI permissions
or network access. Organization-wide controls live in the Gemini Admin Console
or Google Cloud console. The local MDM file
`/etc/antigravity/admin_settings.json` governs enterprise gateway settings
(overriding `AGY_LLM_GATEWAY_*`) and plugin controls (CLI `v1.5.16+`), not
general shell or file permission locks.

On Linux, Antigravity CLI's terminal sandbox isolates shell commands with
kernel namespaces (unprivileged user namespaces). On `v1.5.7+`, personal
accounts default to `auto` mode where the sandbox is available. When
unprivileged user namespaces are unavailable (such as on restricted hosts or
some containers), Antigravity does not fail closed: `enableTerminalSandbox` and
`--sandbox` have no effect, `proceed-in-sandbox` behaves like
`request-review`, and `auto` mode is hidden. Review
[Antigravity's terminal sandbox](https://antigravity.google/docs/sandbox?tab=cli)
before relying on it for untrusted work.

Hardened Codex and Claude Code policies also deny reading and editing
Antigravity's local credential and profile locations
(`~/.t3/userdata/providers/antigravity`, `~/.gemini/antigravity-cli`,
`~/.gemini/antigravity-acp`, `~/.gemini/antigravity-ide`, and
`~/.config/antigravity/byok-secrets.json`) while keeping
`~/.gemini/config/skills` and `~/.gemini/AGENTS.md` accessible. Use
`basaltw agent auth status HOST USER --tool antigravity` and
`basaltw agent doctor --tool antigravity` to inspect environment, settings,
admin-settings, BYOK-secrets, and T3-instance overrides by name and path.

## Accepted convenience boundaries

- Root SSH stays enabled for provisioning, reruns, and recovery. It is key-only,
  restricted by the managed SSH firewall policy, and protected by fail2ban.
- T3 Code's plain HTTP listener remains available for clients that cannot use
  the private CA. Non-loopback access requires a private/non-global source
  allowlist and active UFW. Prefer the printed managed HTTPS URL whenever the
  client can trust the VM CA.
- Provider, Git, and GitHub credentials live under the coding identity.
  Hardened Codex and Claude Code sessions block the common paths listed above,
  but other provider CLIs and arbitrary code running directly as that identity
  can generally read that identity's files. Hardened-user mode rejects inbound SSH forwarding, but do
  not expose personal agent sockets through another channel. GitHub token
  redesign and brokerage are outside this phase.
- Codex-enabled systems run an expiry-aware authentication check as the coding
  identity. It delegates refresh to Codex's own managed flow and never logs or
  copies token contents. This improves availability, not isolation: use a
  separate ChatGPT login stream per VM and revoke it if the VM is compromised.
- T3 Code and agent CLIs use their documented vendor distribution/update
  channels. This reduces arbitrary download sources but does not independently
  prove every upstream artifact or transitive dependency.

## Supply-chain work

For unfamiliar packages or unattended builds, prefer a fresh VM and enable the
hardened posture at creation:

```bash
basaltw setup agent_vm 10.0.0.40 agent --codex \
  --provision-on pve1 \
  --harden-user \
  --git-access read \
  --no-browser-automation \
  --no-default-web-ports
```

Also use repository-specific credentials with the least practical scope, avoid
mounting personal shares, keep secrets outside the working tree, and restrict
VM egress at the hypervisor or network firewall when packages should not reach
the Internet. Snapshot or reprovision the VM instead of treating a clean Git
status as proof that untrusted install scripts made no persistent changes.

The hardened flags limit OS privilege and Codex and Claude Code capabilities.
They do not isolate projects from other files that the same user owns outside
those sessions, inspect dependency behavior, constrain other provider CLIs, or
protect credentials already available to arbitrary processes under that UID.
Use a disposable identity or VM when those boundaries matter.

## Related documentation

- [Command-line reference](../reference/command-line.md)
- [Agentic VMs](agentic-vms.md)
- [Privilege approvals](privilege-approvals.md)
- [SSH authentication](../operations/ssh.md)
- [T3 Code server](t3-code.md)
- [Credentials overview](credentials.md)
- [Agent authentication](agent-authentication.md)
- [Agent browser automation](browser-automation.md)

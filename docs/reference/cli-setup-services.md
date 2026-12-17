# Service and access setup flags

[Documentation index](command-line.md)

### Setup completion access details

After a successful setup, the `Setup Complete!` block includes an `Access:`
section for selected web interfaces and services. It lists each usable URL or
endpoint with a one-line description: T3 Code, the optional protected
device-pairing portal, the generic web server, Gogs, Antistatic services, RDP,
Samba, and SSH. For example, a T3 Code setup with device pairing reports the
generated managed HTTPS endpoints as the usable links.
The direct T3 and Basic Auth listeners are intentionally omitted from this
completion summary.

Setup step output remains live while it runs. Marked warnings and errors are
also deduplicated into a final `Run notes:` section so important non-fatal
issues are easy to find without scanning the full transcript.

On Debian systems, the final summary checks the official Debian stable release
metadata and, on Proxmox hosts, the published Proxmox VE installer index. It
lists newer releases when available. These checks use HTTPS and are best effort.
An unavailable source leaves setup completion unaffected.
The setup summary links to the Debian VM and Proxmox host upgrade procedures.
In the web panel, **Admin controls** shows release notices, links to the vendor
upgrade procedures, and provides **Update system packages** for the local host.
The action requires approval and reports its result under **Activity & diagnostics**.
It runs `apt-get upgrade` against the configured APT sources, retains existing
configuration files, and does not automatically reboot. It does not install
new dependencies needed by held-back packages. Check the configured sources
before running it: this action does not verify that they match the installed
release. For coordinated same-release updates of saved Debian VMs and Proxmox
hosts, use `basaltw rolling-update --help` and review its preflight results.

For a major release transition, first verify backups and follow the applicable
[Debian release notes](https://www.debian.org/releases/stable/release-notes/upgrading.en.html)
or [Proxmox VE 8 to 9 upgrade guide](https://pve.proxmox.com/wiki/Upgrade_from_8_to_9),
including their preparation, repository changes, checks, and reboot steps.
The panel does not automate major release transitions.

Select coding providers with `--codex`, `--claude`, or `--opencode`.
Debian agent, CachyOS, and Ubuntu WSL profiles also support `--antigravity`
for the standalone `agy` CLI. On graphical Debian agents, add
`--antigravity-keyring` to opt into [desktop Secret Service provisioning](../agents/agent-authentication.md#linux-keyring-for-antigravity).
By default setup leaves the existing credential store alone. A patch with
`--no-antigravity-keyring` clears the opt-in without removing packages or tokens.
For Debian agents running T3 Code, the
access summary covers the selected providers' first connection, including
[Claude Code sign-in](../agents/t3-providers.md#claude-code-through-t3),
[OpenCode Zen and Go](../agents/t3-providers.md#opencode-through-t3) and
[Gemini sign-in](../agents/t3-providers.md#gemini-through-antigravity).
Use `basaltw info HOST` on the controller to review saved agent selections.
The general `--agent-tool` selector also accepts repeatable or comma-separated
values. The agent profiles default to `gh` only; coding providers are explicit;
supplied tools add to that set, while `--no-agent-tool` removes selected
defaults. Other profiles retain no implicit agents. Add unrelated packages with
`--apt-install`, and add runtimes with their individual flags. `--godot` works
with every profile, including the headless `agent_vm`; its system-wide launchers
make the engine available in SSH, desktop, T3 Code, and coding-agent shells.
Repeat `--godot-bundle` to give that same target account web-export and
publishing commands without changing its agent configuration.

Any setup with agent features installs a managed `~/.local/bin/basaltw`
launcher for the target user. On a remote setup it uses the source
deployed under `/opt/basaltwater`, so diagnostics and deliberate agent updates
work directly from an SSH, desktop, or T3 Code terminal without a separate
Basaltwater installation on the VM. An existing executable with that name is
retained; setup never overwrites an unmanaged user launcher.

Setup installs the selected workflow skills under `~/.agents/skills` for
Codex and OpenCode, `~/.claude/skills` for Claude Code and
`~/.gemini/config/skills` for Antigravity. Supporting references, scripts,
assets, and agent metadata are copied with each bundle and tracked for safe
refresh and retirement. T3 Code and Godot web setup add their
capability-specific skills. See [Managed agent workflow
skills](../agents/agent-skills.md) for the catalog and reconciliation rules.

T3 Code hosting is selected with `--web-interface t3code`; it is not an `--agent-tool`
provider. On CachyOS, `--t3code-desktop` instead installs or integrates the
upstream-listed AUR desktop package. Rerun with the other flag to switch modes;
desktop and managed web data remain separate and are never deleted or merged.
See [CachyOS desktop setup](../workstations/cachyos.md#t3-code-desktop). The Debian server
path installs Node and T3 Code's upstream per-user background service; see
[t3-code.md](../agents/t3-code.md) for updates, LAN access, pairing, client choices, and
the loopback/HTTPS boundary. With the HTTPS web panel, use **T3 Code → Pair a
device** to create a one-time link. The optional `--device-pairing t3code`
portal provides a lightweight enrollment page on hosts without the main panel.
See [device pairing](../services/device-pairing.md).

For a managed VM/server with a LAN T3 Code service, obtain its one-time
administrative pairing URL from the control system with
`basaltw agent web pair HOST USER` (add `--key PATH` when needed). The
resulting app session includes T3's `access:write` scope for pairing-link and
client-session management. Opening the bare service address is expected to show
T3's pairing-key form; it is not an authenticated session. The local CachyOS
profile does not use this controller-side command; generate its native pairing
link and configure T3 Connect from the [CachyOS guide](../workstations/cachyos.md#t3-code-web-service-host-locally-or-on-a-trusted-lan).

When the protected portal is selected, open the printed **T3 Code pairing
HTTPS endpoint**, answer the Basic Auth challenge, and pair the current browser
or create a link for a desktop/mobile client. Basic Auth protects only enrollment; T3 continues to
own and revoke the resulting device session. The direct HTTP mode is limited
to trusted private source CIDRs and does not encrypt the Basic Auth password.

Codex CLI, Claude Code, OpenCode, and T3 Code are installed from their official
distribution channels. T3 Code uses its documented background-service updater
with lifecycle scripts enabled only for that trusted update; see
[t3-code.md](../agents/t3-code.md) for the exact host-side command and recovery path.
The Codex installer runs with `CODEX_NON_INTERACTIVE=1`,
so setup does not prompt to start Codex or remove a conflicting installation.
The other agent tools are not installed with npm. Any
selected agent installs only that agent's tool and its required installer
dependencies.

On Debian and Ubuntu WSL, setup checks the resolved Codex, Claude Code, and
Antigravity executables with `--version` as the target user on both first
install and refresh (passing `AGY_CLI_DISABLE_AUTO_UPDATE=true` for `agy`).
A shell function alone cannot provide the executable T3 needs. If the
version check fails, inspect the reported path as that user. Setup leaves
an existing broken launcher in place for inspection. For Antigravity, setup
also ensures `~/.local/bin` is on the user's shell PATH. On first install it
creates `~/.gemini/config/skills` and its parent directories with mode `0700`.
When T3 Code is selected, setup checks `agy` against the minimum version
(1.5.1), recommended version (1.5.22), and default service PATH.
Debian Playwright registration runs the resolved Codex executable against
the target user's `~/.codex`. It updates the named MCP entry in one command
so an unsuccessful launch leaves a previous registration in place.

### OpenCode upgrade

Close OpenCode and let T3's OpenCode helper go idle before rerunning full
Linux setup with `--opencode`. Setup selects the latest stable 2.x release
for new installs and replaces a vendor 1.x binary in `~/.opencode/bin`.
Use the owning package manager for external installs. An in-app update
or `basaltw agent update` alone stays on the installed channel.

In the standard posture setup lets a vendor OpenCode 2 in `~/.opencode/bin`
install its own releases. It adds `"update": "auto"` to the global
`~/.config/opencode/opencode.jsonc`, or `opencode.json` when no JSONC file
exists, and keeps the file's comments. OpenCode otherwise only reports a new
release. Setup leaves an existing `update` or legacy `autoupdate` value alone,
so set `"update": "notify"` or `"disable"` to keep that choice. An automatic
install does not restart a running OpenCode server; T3 uses the new release
the next time it starts OpenCode. The hardened posture does not add the
setting and removes one that setup added while its text is unchanged.

Before replacement, setup saves the previous binary, a consistent SQLite
backup, the legacy credential file and the managed plugin and journal when
present. Keep the printed `~/.local/state/basaltwater/installers/opencode-before-v2-*`
directory private. The first catalog load can convert the shared database.
Avoid launching 1.x against it. For recovery, stop both T3 and OpenCode,
preserve the new state separately including SQLite sidecars, then restore
the matching files from that directory under the user's home with no
leftover database sidecars. Restoring the copy loses subsequent changes.

The managed Debian T3 service refreshes the provider before checking
the context hook and catalog. After setup check both tools with
`basaltw agent doctor HOST USER --tool opencode --capability t3code`.

Setup checks that the service and installer resolve the same OpenCode executable.
If they differ, inspect competing installs in Node's bin directory,
`~/.opencode/bin` and `~/.local/bin` before retrying. Setup runs
`opencode models --standalone` in the target user's home before starting T3
(`opencode models` on legacy 1.x). This loads plugins and the model catalog.
The first load can take several minutes. A missing catalog or a three-minute
timeout produces a warning. Check the local command, then refresh provider
status in T3. Setup sends no model prompt.

### Credential seeding and config copy

- `--git-auth`, `--git-auth-file`, `--git-auth-token`, and `--git-auth-credential` seed only a missing selected GitHub host entry, preserve target-managed credentials on rerun, and run `gh auth setup-git`. Named workspace references persist on the controller; token values and staged payloads do not enter setup history.
- `--agent-auth login` retains or renews target Codex auth and starts device authorization when needed in a terminal. Unattended setup fails clearly when authorization is required.
- Explicit `--agent-auth-file TOOL PATH` seeds that provider's missing credentials without requiring the tool on the controller. For OpenCode this only applies before a database exists. Other providers retain their defaults. A Codex file also replaces refresh-required auth when the staged source is unambiguously current. Coding-agent active copying is removed. `--git-auth active` remains GitHub-specific and requires controller `gh` only when its token is keyring-backed.
- `--agent-config active` copies selected controller files. Review the
  [provider settings exclusions](../agents/agent-authentication.md#non-secret-agent-configuration)
  before using it. Config copying preserves existing directory permissions,
  replaces files individually and rejects linked or non-regular file destinations.
- Selected coding providers receive non-secret managed workflow skills.
  T3 Code adds its focused service and HTTPS-gateway guidance.
  Basaltwater does not copy T3 Code credentials.

The root-only upload payload is removed after selected config is applied and
credentials are reconciled. Repositories are never cloned or cached on the
controller: the target VM performs each HTTPS clone after GitHub credentials
are configured.
Public repositories on any reachable Git host work without credentials. Agent
repository URLs with embedded credentials, SSH/scp syntax, and non-HTTPS schemes
are rejected. A requested repository that cannot be cloned stops setup, while an
existing repository is preserved only when its origin exactly matches.
Private non-GitHub origins use the separate `--git-credential` flow. Its
password is resolved from the workspace credential store, never embedded in a
repository URL or saved setup declaration. `--git-ca-certificate` optionally
adds origin-scoped trust for an internal CA or self-signed service certificate.
The source may be a local file or a certificate read directly from another
Basaltwater host over host-key-verified SSH, so no intermediate controller copy
is required. It does not disable certificate verification globally. The target
stores the credential in a dedicated mode-`0600` file because unattended Git
and Git LFS need persistent access.

## Choose a topic

- [Agent diagnostics and storage commands](cli-agent-diagnostics.md) Manifest, doctor, visuals, capacity, and cleanup.

- [Agent workflows and maintenance commands](cli-agent-operations.md) Worktrees, model policy, tasks, memory, support bundles, updates, and authentication.

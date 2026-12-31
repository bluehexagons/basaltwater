# Agent host setup flags

[Documentation index](command-line.md)

### Shared controller options

`setup` and `patch` accept repeatable `--options-file PATH`. Use a trusted,
regular UTF-8 file up to 64 KiB with one long option per line. Relative
paths start in the controller's working directory. The reader rejects
symlinks, empty files, nested files and unsupported options.

Use `--flag`, `--option value` or `--option=value`. Quotes group words, as in
`--git-name "Example Developer"`. An unquoted `#` starts a comment. Shell
commands and variables are never evaluated. Keep secrets out of these files.
Specify the host, account, workspace, credentials and run controls separately.

Files expand at their position in the command. Later scalar settings win,
repeatable options accumulate, and mutually exclusive options still conflict.
Repeat `--access-source` once per address. A patch follows the usual provider
replacement rules even when the provider comes from a file.

Supported options include the following groups.

| Group | Options |
| --- | --- |
| Profile settings | `--timezone`, `--tags`, `--memory`, `--cores`, `--swap-mode` |
| Agents | `--codex`, `--claude`, `--opencode`, `--antigravity`, `--gh`, `--no-gh`, `--agent-tool`, `--no-agent-tool`, `--agent-auth`, `--agent-workspace` |
| Git | `--git-access`, `--git-name`, `--git-email`, `--git-lfs`, `--no-git-lfs`, `--repo` |
| Software | [Software switches](../../lib/software_options.py) such as `--python`, `--node`, `--go` and their supported `--no-` forms |
| Interfaces | `--t3code-ready`, `--t3code-desktop`, `--browser`, `--browser-automation`, `--no-browser-automation`, `--web-interface`, `--web-interface-port`, `--web-port` |
| Client access | `--access-source`, `--ssh-access-source`, `--rdp-source`, `--web-interface-source`, `--web-interface-lan`, `--no-web-interface-lan` |

Normal profile and command restrictions apply. See the
[two-VM example](../agents/agentic-vms.md#share-options-across-controller-commands).

### Agent host flags

These flags prepare a Debian VM or local control plane for agentic coding. Their
availability remains profile-specific; `agent_cachyos` accepts only its local
workstation subset documented in [CachyOS](../workstations/cachyos.md). `agent_vm` is the
recommended terminal-only profile,
`agent_workstation` adds a desktop and Firefox ESR, and `agent_code_vm` adds
the T3 Code web service, RDP, read-write Git and target-owned login when
Codex is selected. Choose client sources and GitHub sign-in explicitly.
Without source limits T3 uses loopback and RDP has a global rate limit.
Playwright remains an explicit
fallback through `--browser-automation playwright` for SSH-only or standalone
Codex and OpenCode sessions.
The [`agent_vm_lite` profile](../agents/agentic-vms.md#a-low-memory-coding-vm)
targets 2 GiB with an SSH-first baseline. T3 Code and the standalone pairing
portal are opt-in.
The other Debian agent profiles default to GitHub CLI. Select at least one
coding provider explicitly with `--codex`, `--claude`, `--opencode`, or
`--antigravity`.
`--agent-tool` values add to those
defaults and accept comma-separated lists; use `--no-agent-tool` to remove a
default. On a patch, naming coding providers replaces the provider list.
Use `--codex --claude` to keep both, or `--no-agent-tool claude` to remove
only Claude from the selection. Changing the selection does not uninstall
old clients. The full profile does not choose Proxmox capacity. It installs Node.js
automatically for T3 Code, while Go and other project runtimes remain optional.
The coding identity remains in the `sudo` group by default, but its sudo use
requires the account password. `--nopasswd` restores the former VM-wide
`NOPASSWD:ALL` policy for convenience, while leaving Codex's capable standard
feature set available. `--harden-agent` instead removes administrator and
root-equivalent supplementary groups. `--harden-user` adds
a private home, password lock, sensitive system-data/device-group removal,
disabled SSH forwarding and user rc, and disabled systemd lingering, making it
suitable for headless CI/CD and disposable evaluation; it cannot be combined
with RDP. Codex sessions use auto-reviewed workspace permissions by default;
standard sessions still allow an explicit user or client selection of full
access and YOLO-like modes. Hardened sessions stay in the workspace boundary
with no approval escalation and also disable live web search, common
credential-path reads, apps/plugins, MCP servers, native browser/computer use,
remote control, and unmanaged hooks. Hardened Claude Code sessions accept only
managed permission rules, run Bash in a sandbox without network access, and
cannot use bypass permissions, web tools, or unmanaged MCP servers. Antigravity
has no equivalent local CLI permission-lockdown file, so `--harden-agent`
applies Linux account restrictions and hides Antigravity's credential paths
from hardened Codex and Claude Code sessions only. See
[Agentic coding security](../agents/agent-security.md) for the exact
boundaries and supply-chain guidance.

`--approval-panel [PORT]` installs a standalone HTTPS approval service with
its own password on the managed host, using port 9444 by default. The main
web panel includes approvals with its existing login. Use
`--web-panel --approval-panel` for two logins to the same request queue.
Use `--no-privilege-broker` to disable the engine. On agent VMs,
`--privilege-broker` without a standalone password flag requires the main
panel and removes any standalone listener.
Neither panel changes the account's sudo policy. Use
[`--no-sudo`](../agents/privilege-approvals.md#change-direct-sudo-access)
to remove direct sudo independently, or `--sudo` to restore it.
The standalone flag replaces the former `--privilege-broker [PORT]` syntax;
saved standalone configurations retain their listener.
See [Privilege approvals](../agents/privilege-approvals.md)
and the complete [Agentic VM examples](../agents/agentic-vms.md).
The shared CLI baseline includes [terminal Vim](../workstations/workstation-profiles-and-software.md#terminal-vim),
`ripgrep` (`rg`), `jq`, SQLite, `file`, `tree`, `make`, and `patch`. The
coding profiles also install ShellCheck. Select `--data-analysis` for Python
analysis tools and `--jupyterlab` for interactive notebooks. Image, audio, and video processing tools remain opt-in
through `--av-tools`; OpenGL inspection and API tracing remain opt-in through
`--gl-tools`.
After setup, Debian agents can request a saved software flag or an exact Debian
package. The owning controller collects approved changes with
`basaltw agent software sync HOST --watch`.
[Software requests and examples](../agents/privilege-approvals.md#request-software-for-a-debian-agent)

Setup prompts securely for missing account passwords and for credentials when
the standalone pairing portal is selected.
`server_lite` omits the standard firewall and generic CLI bundle, so use it
only when that lighter profile is intentional.

The agent setup model separates explicit tool installation, VM-level Git
policy, authentication payloads, and non-secret agent configuration. See
[agent authentication](../agents/agent-authentication.md) and [Git
access](../agents/git-access.md) for those workflows.
See [`browser-automation.md`](../agents/browser-automation.md) for the separate
Playwright runtime, MCP registration, and browser security model.

For a headless T3 Code VM without selecting a broader profile, use
`--t3code-ready`. It adds GitHub CLI, the T3 web service and native pairing
commands. A new setup defaults to read-write Git. Use `--git-access read`
or `--git-access none` to override that default. A patch keeps the saved
Git policy unless you change it. When the HTTPS web panel is configured
for the coding account, its **T3 Code** card offers browser and app pairing.
Provider credentials remain opt-in through the normal
`--git-auth-credential` and `--agent-auth` options.
When setup selects GitHub CLI alongside the T3 web service, it upgrades apt
packages below T3's supported GitHub CLI version. See
[server-side Git checks](../agents/t3-providers.md#server-side-git-checks).

```bash
basaltw setup agent_vm 10.0.0.10 agentuser --codex \
  --agent-config active \
  --git-access read --repo https://github.com/user/my_codebase.git
```

For a provisioned graphical coding VM, use the full profile while keeping
capacity and project runtimes explicit:

```bash
basaltw setup agent_code_vm 10.0.0.11 agentuser \
  --provision-on pve1 --name agent-1 \
  --memory 4G --cores 4 --storage root local-lvm 32G \
  --opencode --lan-access
```

The profile supplies T3 Code, RDP, read-write Git, GitHub CLI,
and target-owned Codex subscription login when Codex is selected. The example
uses `--lan-access`, while a narrower deployment can use
`--access-source` or the service-specific source flags. Setup uses hidden
prompts for omitted passwords. When you select the standalone pairing portal,
an empty portal password reuses the target account password. Use
`--git-access none --git-auth none --agent-auth none` or the `--no-*` switches
when a deployment needs a narrower posture.

After [installing the launcher](../getting-started/installation.md), configure the local control plane:

```bash
sudo basaltw setup control_plane localhost "$USER"
```

To convert a Debian desktop to one shared XFCE/XRDP session, first log out
graphical sessions and run from SSH or a text console. Console graphical login
is disabled. Select the agent tools needed (GitHub CLI and Codex here):

```bash
sudo basaltw setup workstation_dev localhost "$USER" \
  --control-plane --gh --codex --desktop xfce --rdp --rdp-existing-password
```

| Flag | Description |
|------|-------------|
| `--t3code-ready` | Add GitHub CLI and the T3 web service. Defaults to read-write Git on setup. Requires explicit provider selection. |
| `--nopasswd` / `--no-nopasswd` | Retain or remove unrestricted passwordless sudo for the VM setup identity; capability opt-in |
| `--no-sudo` / `--sudo` | [Remove direct sudo](../agents/privilege-approvals.md#change-direct-sudo-access), privileged groups and polkit access for the agent or runner VM account, or explicitly restore password-required sudo. |
| `--privilege-broker` / `--no-privilege-broker` | Enable [web panel approvals](../agents/privilege-approvals.md) or disable the engine without changing sudo policy. On agent VMs, enabling removes the standalone panel unless a standalone password flag selects it. Disabling keeps audit history. |
| `--approval-panel [PORT]` / `--no-approval-panel` | Enable or remove a separately authenticated standalone HTTPS panel at the managed host (port 9444 by default); main-panel approvals remain available when only this listener is removed |
| `--approval-panel-password [PASSWORD]` or `--privilege-broker-password [PASSWORD]` | Both spellings enable the standalone panel and set its password. Omit the value to prompt privately. To [keep both logins](../agents/privilege-approvals.md#keep-both-approval-logins) on reruns, use `--web-panel --approval-panel` without password flags. A command-line value may appear in shell history and process arguments. |
| `--harden-agent` / `--no-harden-agent` | Apply or remove administrator/root-equivalent supplementary-group restrictions and the stricter agent policy |
| `--harden-user` / `--no-harden-user` | Apply or remove the password lock, private home, sensitive system-data/device-group restrictions, SSH forwarding/user-rc restrictions, and disabled lingering; enabling implies agent hardening and is incompatible with RDP |
| `--codex`, `--claude`, `--opencode` | Select coding providers; combine flags to install more than one; agent setups require at least one |
| `--antigravity` | Use an existing `agy` or run Google's official installer as the target user on `agent_vm`, `agent_vm_lite`, `agent_workstation`, `agent_code_vm`, `agent_cachyos`, or `server_wsl`. Windows PowerShell setup uses `-AgentTool antigravity`. [Install and sign in](../agents/agent-authentication.md#antigravity-cli). |
| `--agent-tool TOOL[,TOOL...]` | General tool selector (`gh`, `codex`, `claude`, `opencode`, `antigravity`). The `gh` value remains equivalent to `--gh`. |
| `--no-agent-tool TOOL[,TOOL...]` | Disable one or more default or saved agent tools |
| `--web-interface INTERFACE` | Install an explicit headless web interface; currently `t3code`; CachyOS uses its local user service |
| `--t3code-desktop` | Latest CachyOS only. Use an installed [terminal AUR helper](../workstations/cachyos-install.md#prepare-an-aur-helper) to install or update `t3code-bin` with package-review prompts. Disable the Basaltwater web service and preserve its data. Mutually exclusive with `--web-interface`. |
| `--web-interface-host IP` | Bind address for the selected web interface; managed Debian profiles default to loopback even with sources, and CachyOS accepts loopback or an explicit private IPv4 |
| `--web-interface-port PORT` | TCP port for the selected web interface; default `3773` |
| `--web-interface-lan` / `--no-web-interface-lan` | Allow or remove the [inferred private LAN](../agents/t3-network.md#connect-a-browser-or-app-over-the-lan) for managed Debian T3 Code and standalone pairing. Explicit sources and other services are unchanged. |
| `--web-interface-source IP_OR_CIDR` | Managed VM/server source restriction for HTTPS and any direct LAN access; repeatable; CachyOS uses `--web-interface-host` for direct LAN mode |
| `--no-web-interface` | Disable profile-provided web interfaces. On managed Debian profiles, stops the T3 service and removes its ingress and standalone pairing portal while preserving T3 data. |
| `--no-web-interface-source` | Clear explicit web-interface source ranges while keeping any inferred LAN grant |
| `--web-port PORT` | Manage an additional TCP web port through guest UFW; repeatable and source-restricted when generic sources are set |
| `--default-web-ports` / `--no-default-web-ports` | Manage the optional full agent VM port set of TCP 80, 443, 8080 and 8081 |
| `--device-pairing PROVIDER` | Install the optional standalone enrollment portal, currently for `t3code`. Use the HTTPS web panel for integrated pairing. CachyOS uses native T3 pairing. |
| `--device-pairing-port PORT` | Pairing portal port; default `3774` and must differ from the web-interface port |
| `--device-pairing-auth-file PATH` | Controller-local Nginx htpasswd file for the portal; transient and not saved |
| `--device-pairing-password PASS` | Controller-local portal password; hashed locally, transient, and not saved; the portal username defaults to the setup username. A command-line value may appear in shell history and process arguments; prefer a hidden prompt or password file. |
| `--no-device-pairing` | Remove the standalone portal, its ingress, and its password file. The HTTPS panel can still enroll devices. |
| `--browser-automation PROVIDER` | Install and register explicit agent browser automation; currently `playwright`, with selected Codex and/or OpenCode required |
| `--no-browser-automation` | Disable profile-provided browser automation |
| `--refresh-packages` | Force the APT update/upgrade and versioned runtime checks that normal reruns skip when their completion state is already present |
| `--git-access POLICY` | Set the VM's declared agent Git policy: `none`, `read`, or `read-write` |
| `--git-host HOST` | Select the GitHub CLI credential host; authenticated GitHub setup currently supports `github.com` |
| `--git-credential HTTPS_ORIGIN USERNAME` | Configure target-user Git and Git LFS authentication for one non-GitHub HTTPS origin using the matching workspace credential; repeatable |
| `--git-ca-certificate HTTPS_ORIGIN SOURCE` | Trust a local PEM path or retrieve one from an authenticated `ssh://USERNAME@HOST/ABSOLUTE_PATH` source, scoped only to one managed Git HTTPS origin; repeatable |
| `--no-git-credentials` | Remove all Basaltwater-managed Git HTTPS credentials, helper configuration, and private CA files from the target user |
| `--git-auth none` | Clear the saved GitHub credential selection and retain the target login |
| `--git-auth-file PATH` | Seed a missing selected-host `hosts.yml` entry or one-line GitHub token from a controller-local file |
| `--git-auth-token TOKEN` | Seed missing GitHub credentials with a classic or fine-grained access token; token is transient and omitted from saved commands |
| `--git-auth-credential NAME` | Resolve a GitHub token from the named workspace credential; save only the name for controller reruns |
| `--agent-auth login\|none` | Authorize Codex on the target (default for Debian agent profiles), or disable Codex login; independent of GitHub auth and other providers' explicit files |
| `--agent-auth-file TOOL PATH` | Stage one selected agent credential from a controller-local file at its canonical target path; `gh` accepts a hosts file or one-line token; setup otherwise preserves existing credentials, except for safe stale-Codex refresh; repeatable |
| `--agent-config active` | Copy known non-secret config from the active controller; does not copy auth files |
| `--interactive` | Prompt for tools, HTTPS repositories, Git policy, and credential sources |
| `--repo GIT_URL` | Clone an HTTPS repository below the selected agent workspace; repeatable |
| `--git-lfs` / `--no-git-lfs` | Install Git LFS, initialize it for the target user, and do so before every requested repository clone; the opt-out clears a saved choice |
| `--agent-workspace PATH` | Set the repository clone root; defaults to the target user's `~/repos` and may use a verified named-disk mount. Setup makes the login user its owner, along with any directories it creates above it |
| `--backup SOURCE DESTINATION INTERVAL [keep=N] [git=include]` | Copy a directory on a schedule; `keep=N` adds dated restore points in place of one mirror; `.git` is skipped unless included; repeatable. See [Backups](../storage/backups.md) |

New agent VMs allow only selected web services unless you opt into the four
common development ports with `--default-web-ports`. Repeat `--web-port`
for individual development servers. Saved settings survive upgrades. Use
`--no-default-web-ports` to drop the common set while retaining
explicit `--web-port` values. The rules are global when no generic access
source is set and source-restricted otherwise; applications must still bind a
reachable interface and provide their own authentication and transport
security. Local control planes, hardware, containers, and
`server_lite` and `agent_vm_lite` do not receive the defaults. An explicit `--web-port` still
enables the standard SSH-rate-limited UFW policy for `server_lite`.

GitHub credential input requires `--git-access read` or `--git-access
read-write`; `none` is the public/unauthenticated repository mode.
Choose one GitHub source. For a separate fine-grained token per VM, enter it
with `basaltw credentials set vm-1-github --service github --destination vm-1.example`, then pass
`--git-auth-credential vm-1-github`. The name is a local reference, not a GitHub
username. All profiles leave controller logins on the controller. Prefer a saved credential or protected token file over a token in
shell history and process arguments. See [Git access](../agents/git-access.md).

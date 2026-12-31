# Agentic VMs

This guide helps you choose and configure a Basaltwater VM for coding agents.
It covers both headless and graphical machines, from a narrow disposable
environment to a fully capable coding desktop. Start with a fresh VM when an
agent will inspect unfamiliar repositories or execute unfamiliar build scripts.

The setup command runs from a trusted controller. The target account is the
coding identity that runs Codex, OpenCode, T3 Code, and project tools. Root SSH
remains the provisioning and recovery path; it is separate from the coding
identity's privileges.

## Choose a configuration

| Configuration | Profile | Suitable for | Privilege model |
| --- | --- | --- | --- |
| Headless coding VM | `agent_vm` | SSH, terminal agents, CI-like project work | Password-required sudo by default, or browser-approved operations |
| Low-memory coding VM | `agent_vm_lite` | One interactive agent over SSH or headless T3 Code | Password-required sudo by default, or browser-approved operations |
| Full coding VM | `agent_code_vm` | T3 Code, RDP, Git write access, and target-owned Codex authentication | Browser-approved operations recommended; it keeps the agent capable without reusable root access |
| Unrestricted maintenance VM | `agent_code_vm` or `agent_vm` with `--nopasswd` | A VM where a trusted operator intentionally wants agents to administer the whole guest | Unrestricted passwordless sudo; use only for trusted work and disposable guests |
| Hardened evaluation VM | `agent_vm` with `--harden-user` | Unfamiliar code, unattended work, and disposable evaluation | No escalation path; many agent, browser, network, and credential capabilities are disabled |

`agent_workstation` is the graphical alternative when you need a desktop and
Firefox with a smaller default tool set. See
[Agentic coding security](agent-security.md) for the exact security boundaries
of each privilege posture.

These agent profiles require an explicit provider selection. When Codex is selected,
they default to target-owned Codex subscription login. GitHub
authentication always requires an explicit source or target sign-in. Claude and OpenCode
credentials are never copied implicitly. See [provider authentication
defaults](agent-authentication.md#credential-sources) for independent overrides.

## Share options across controller commands

Keep one command per VM and move repeated flags into a file on the
controller. For example, save the following as `coding.options` for two
existing Debian VMs.

```text
# Shared development tools
--timezone UTC
--codex
--agent-auth none
--git-access read
--python
```

```bash
basaltw setup agent_vm 192.0.2.21 agent --options-file coding.options --dry-run
basaltw setup agent_vm 192.0.2.22 agent --options-file coding.options --go --git-access none --dry-run
```

The second VM adds Go and explicitly disables Git access. Both skip Codex
sign-in during setup. Omit `--agent-auth none` if you want the normal
target login flow. Review each preview, then remove `--dry-run` to apply.

Rerun the original commands to pick up edits to the file. The controller
saves the resolved settings, so `cmd` prints the individual options and
`deploy` keeps the saved choices. See the [supported file options](../reference/cli-agent-hosts.md#shared-controller-options)
for syntax and merge rules.

## A low-memory coding VM

`agent_vm_lite` keeps the shared terminal tools, SSH hardening, firewall, and
security updates. Select a coding provider explicitly. GitHub CLI, project
runtimes, browser automation, and the T3 service are opt-in. The default opens
only SSH for remote access and omits the independent Codex task worker. Choosing
the main web panel with Codex also enables the worker.

For one interactive Codex session with optional T3 Code, start with a fresh
Debian VM with 2 vCPUs, 2 GiB RAM, 16 GiB of root storage and 2 GiB of swap.
Run this on the controller, replacing the example IPv4 address and Proxmox
registry name with an available guest address and your enrolled node.

```bash
basaltw setup agent_vm_lite 192.168.1.61/24 agent \
  --provision-on pve1 --name agent-lite-1 \
  --memory 2G --cores 2 --storage root 16G \
  --swap-file burst /swapfile 2G \
  --codex --web-interface t3code \
  --device-pairing t3code \
  --web-interface-lan
```

This allows the VM's LAN (`192.168.1.0/24`) to reach the portal and T3 HTTPS
endpoints. To allow a single client, replace `--web-interface-lan` with
`--web-interface-source 192.168.1.42`. Run from a terminal to provide the
portal password and authorize Codex. For unattended setup supply a
[pairing password file](../services/device-pairing.md#configure-it).

This command opts into the lightweight pairing portal and its HTTPS gateway.
Follow the printed pairing HTTPS URL to enroll a browser. For
the T3 app, open the portal's `/devices` page and choose **Pair another T3
Code client**. If setup issues a VM-local certificate, enroll the
[VM CA on the connecting device](../services/client-ca-trust.md). For the
full panel on this profile, replace `--device-pairing t3code` with
`--web-panel --ssl --web-panel-password` and pair from its **T3 Code** card.

For SSH-only operation, omit `--web-interface t3code`, `--device-pairing t3code`
and `--web-interface-lan` on a fresh VM. On a VM that already runs managed T3,
rerun setup with `--no-web-interface` to stop T3 and remove its ingress and
portal while preserving T3 data. With T3 and a trusted source, you can omit
both enrollment pages and run `basaltw agent web pair 192.168.1.61 agent`
on the controller to create a [LAN pairing link](t3-network.md#connect-a-browser-or-app-over-the-lan).
With neither a source nor a panel, use the loopback service through [the T3 app's SSH connection](https://github.com/pingdotgg/t3code/blob/v0.1.12/docs/user/remote-access.md#desktop-managed-ssh)
or a manual tunnel. Without an allowed source, the gateway's HTTPS endpoints
also accept loopback connections only. For a separately hosted HTTPS client, use
[T3 Connect](../services/device-pairing.md#t3-connect-management) or an
HTTPS endpoint that the client can reach and trust.

## A headless coding VM with browser-approved privileged actions

This is a good default for a terminal-only agent. It gives the coding account
the normal agent toolchain and read-only Git access while removing its direct
sudo authority. The user can still approve a supported maintenance action from
their own device.

```bash
basaltw setup agent_vm 192.168.1.50 agent --codex \
  --agent-config active \
  --git-access read \
  --repo https://github.com/example/project.git \
  --access-source 192.168.1.0/24 \
  --no-sudo \
  --approval-panel \
  --approval-panel-password
```

The final flag prompts for an independent approval-page password. Do not use
the Linux, Git, T3, or web-panel password again. After setup, the agent makes a
request such as:

```bash
basaltw agent privilege request system.reboot \
  --reason "Apply the installed kernel update" --json
```

It receives a review URL. Open that URL on your own trusted device, sign in,
review the exact operation and effect, then approve or deny it. The agent never
gets a sudo session or the approval password. See [Privilege approvals](privilege-approvals.md)
for the supported actions, service allowlists, recovery path, and policy rules.

## A fully capable coding VM with a linked approval panel

`agent_code_vm` is the complete graphical profile. It includes T3 Code,
RDP, read-write Git and GitHub CLI.
Select providers explicitly with `--codex`, `--claude`, `--opencode`, or
`--antigravity`. Selected Codex gets target-owned login. Add OpenCode and Playwright when the project
needs those tools. This example includes approvals in the web panel and also
installs the standalone approval page with its independent password.
Set `RDP_PASSWORD` through your secure secret source for the desktop account;
it is separate from the panel and approval passwords. Set
`PANEL_PASSWORD` through the same approved secret source for the panel.

```bash
basaltw setup agent_code_vm 192.168.1.60 agent \
  --provision-on pve1 --name full-agent-1 \
  --memory 8G --cores 4 --storage root local-lvm 64G \
  --password "$RDP_PASSWORD" \
  --codex --opencode \
  --browser-automation playwright \
  --lan-access \
  --web-panel 9443 --ssl \
  --web-panel-password "$PANEL_PASSWORD" \
  --no-sudo \
  --approval-panel \
  --approval-panel-password
```

The `--password` and `--web-panel-password` options pass values in command-line
arguments. A shell variable keeps the literal value out of shell history, but
process inspectors may still see the expanded argument. Run setup from a
trusted controller and never put literal credentials in a saved or committed
command. The approval password flag prompts without displaying the secret.
Keep the panel password separate from the approval-page password. The web
panel's **T3 Code** card opens device pairing with the panel login. Its
**Admin controls** page includes an integrated review queue using the panel
login. Its **Privilege approvals** service link opens the standalone HTTPS
origin using its own password and service identity. Keep both
passwords out of agent-controlled browsers. To keep the same restricted
account and use only the main panel login, replace the two standalone
options with [`--privilege-broker`](privilege-approvals.md#use-only-the-web-panel-on-an-agent-vm).
On a new VM, omit `--no-sudo` to keep password-required sudo with either
panel. On an existing restricted VM, [restore sudo explicitly](privilege-approvals.md#change-direct-sudo-access).

This is a fully capable development machine, not an unrestricted root machine.
Codex/OpenCode can use the normal standard capabilities, T3 Code and browser
automation are present, and the user can approve the narrow operations offered
by the broker. That boundary is usually preferable to `NOPASSWD:ALL` because a
prompt injection or compromised repository cannot retain root access.

For a VM accessed through a VPN, VLAN, or another routed management network,
replace `--lan-access` with the precise `--access-source` range. Review
[Client CA trust](../services/client-ca-trust.md) and enroll the managed VM CA on the
device used for the panel and approval page; do not bypass certificate warnings.

To give an agent VM a hard drive for tool downloads, test captures, large files
and backups, see [Use an SSD and a hard drive in one VM](../storage/ssd-and-hdd.md).

## An intentionally unrestricted maintenance VM

Use this only when the operator has deliberately decided that the agent should
be able to administer the whole guest without a browser approval. It is useful
for a disposable maintenance VM or a tightly controlled project, but any code
running as the agent account can use root through sudo.

```bash
basaltw setup agent_code_vm 192.168.1.70 maintainer \
  --provision-on pve1 --name maintenance-agent-1 \
  --memory 8G --cores 4 --storage root local-lvm 64G \
  --password "$RDP_PASSWORD" \
  --codex --opencode \
  --browser-automation playwright \
  --lan-access \
  --nopasswd
```

Do not combine `--nopasswd` with `--no-sudo`, `--approval-panel`, `--harden-agent`, or
`--harden-user`. Keep it off machines that hold personal credentials, trusted
network access, or data you cannot readily replace. A VM snapshot before work
and a short-lived project-specific credential set make this mode more practical
to recover from.

## A hardened disposable evaluation VM

Use a fresh VM for untrusted dependencies or repository analysis that does not
need interactive browser, plugin, credential, or elevation features:

```bash
basaltw setup agent_vm 192.168.1.80 evaluator --codex \
  --provision-on pve1 --name evaluation-agent-1 \
  --harden-user \
  --git-access read \
  --no-browser-automation \
  --no-default-web-ports
```

Hardened mode intentionally has no browser approval fallback. If work requires
packages, network access, a browser, credentials, or root actions, create a
separate VM with the appropriate explicit profile rather than weakening this
one in place.

## Day-two operation

For native game and Animator development, add `--game-dev` to a Debian VM
setup. It provides build tools, dependency headers, shader checks, headless
captures, debugging/cache tools, and Electron runtime libraries. Project-owned
SDL bootstraps and compiler pins still apply. Add `--container-tools` for
baseline-compatible packaging through rootless Podman; `--debug-tools` is the
smaller debugging bundle when the full game bundle is unnecessary. See
[project tooling](project-tooling.md).

For Electron applications, follow the
[isolated Electron/Xvfb testing recipe](../../common/agent_skills/basaltwater-project-development/references/electron-testing.md).
It covers inherited `DISPLAY`, sandboxed test launches, renderer evidence and
retained logs. An older four-vCPU VM can support development and stress checks;
allocate more CPU headroom for profiling, avoid concurrent builds during timed
runs, and run performance acceptance on representative target CPU/GPU hardware.
Adding vCPUs alone does not reproduce a target CPU's single-thread performance
or supply GPU acceleration.

`--python` adds uv for isolated Python tools. `--av-tools` and `--gl-tools`
provide media inspection and OpenGL tracing; these are separate from GPU
acceleration, which depends on the virtual hardware and graphics driver.
Use `--git-lfs` when repositories contain LFS assets, and `--mount-smb` when
agents need source assets from an existing share. Browser automation and T3
Code should follow the chosen profile and browser guide.
An explicit `--no-browser-automation` is retained by remote setup and saved
refresh, suppressing both browser installation and existing-browser reconciliation.

After setup, verify the agent environment from the controller:

```bash
basaltw agent doctor 192.168.1.60 agent --all-capabilities --json
basaltw agent maintenance status 192.168.1.60 agent
```

When maintaining setup commands on a controller, preview the edited
command with `--dry-run`. Check the changes since the last successful run,
including any coding providers dropped by a patch. To recover the previous
command even after a failed attempt, run
`basaltw cmd 192.168.1.60 --last-success --multiline`. See
[reviewing a collection of setup commands](../operations/operations.md#review-a-collection-of-setup-commands)
for filtering, redaction and the limits of this comparison.

Use `basaltw info` and `basaltw cmd` before changing a saved VM. Add
features with `patch`, first using `--dry-run`. To add the approval panel to an
existing compatible agent VM, run:

```bash
basaltw patch 192.168.1.60 agent \
  --approval-panel \
  --approval-panel-password
```

Changing from `--nopasswd` or a hardened posture requires explicitly removing
that posture as described in [Privilege approvals](privilege-approvals.md).
Adding a panel keeps the existing account policy. To restrict the account,
include `--no-sudo` and end old sessions to discard previous group memberships.

## Related guides

- [Agent systems](README.md)
- [Agentic coding security](agent-security.md)
- [Privilege approvals](privilege-approvals.md)
- [Privilege broker reference](privilege-broker-reference.md)
- [Minimal web panel](../services/web-panel.md)
- [Agent authentication](agent-authentication.md)
- [Agent browser automation](browser-automation.md)
- [T3 Code server](t3-code.md)

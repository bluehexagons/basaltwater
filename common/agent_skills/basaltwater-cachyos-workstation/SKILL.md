---
name: basaltwater-cachyos-workstation
description: Set up or refresh a CachyOS KDE workstation, diagnose packages and providers, or check installed agent skills.
metadata:
  managed-by: basaltwater
---

# CachyOS coding workstation

Use the existing user's Plasma Wayland session. The `agent_cachyos` profile
manages selected tools. Leave drivers, login, groups, networking and power
policy with the owner. Keep production publishing on its designated systems.

| Task | Start here |
| --- | --- |
| Check readiness | [Diagnosis](references/setup-and-diagnosis.md#diagnose-and-report) with `basaltw local cachyos-doctor --attention --json` |
| Missing or outdated skills | [Check the provider catalog](references/setup-and-diagnosis.md#check-installed-skills) |
| Change tool selection or refresh | [Setup](references/setup-and-diagnosis.md#install-and-refresh-tools) and [AUR prerequisites](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/cachyos-install.md#prepare-an-aur-helper) |
| Commission remote Godot or streaming access | [Remote development](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/cachyos-development.md) |
| Configure or adopt SSH | [Access policy](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/cachyos-install-ssh.md#ssh-access) |

Review SSH selection before setup. Local setup detects the current service.
Remote setup needs existing SSH and a non-root sudo account. Enabling SSH
normally selects private IPv4 firewall access. A temporary enrollment window
requires explicit selection and an ordinary refresh closes it. Preserve key
access when adopting an existing service.

Use `basaltw agent context` outside a repository. In a Git checkout, use
`basaltw agent manifest . --capability workstation` for tool and GPU discovery.
Verify actual builds, exports or capture separately. For application
control, worktrees or T3 operations use the matching CachyOS skill. The profile
does not provision Debian XRDP or managed Playwright.

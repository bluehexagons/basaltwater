---
name: basaltwater-cachyos-workstation
description: Set up or refresh a CachyOS KDE workstation, diagnose packages and providers, or check installed agent skills.
metadata:
  managed-by: basaltwater
---

# CachyOS workstation

Use the existing Plasma Wayland account. `agent_cachyos` manages selected
tools. Leave drivers, login, groups, networking and power policy to the owner.

- [Diagnose](references/setup-and-diagnosis.md#diagnose-and-report) with
  `basaltw local cachyos-doctor --attention --json`. Use
  `basaltw agent manifest . --capability workstation` in a Git checkout for
  tool and GPU discovery. Verify actual builds and captures separately.
- [Check installed skills](references/setup-and-diagnosis.md#check-installed-skills)
  with `basaltw agent context --json` from any directory.
- [Setup and refresh](references/setup-and-diagnosis.md#install-and-refresh-tools)
  · [AUR](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/cachyos-install.md#prepare-an-aur-helper)
  · [Remote development](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/cachyos-development.md)

Review [SSH](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/cachyos-install-ssh.md#ssh-access) before setup.
Local setup detects the service. Remote setup needs working SSH and a
non-root sudo account. Preserve key access. Enabling SSH normally selects
private IPv4 firewall access. Enrollment is opt-in and closes on ordinary
refresh. This profile provides neither Debian XRDP nor managed Playwright.

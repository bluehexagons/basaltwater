---
name: basaltwater-cachyos-workstation
description: Install, refresh or diagnose tools in a human-operated CachyOS KDE account.
metadata:
  managed-by: basaltwater
---

# CachyOS workstation

Use the existing Plasma Wayland account. `agent_cachyos` manages selected
tools. Leave drivers, login, groups, networking and power policy to the owner.

- [Diagnose](references/setup-and-diagnosis.md#diagnose-and-report) with
  `basaltw local cachyos-doctor --attention --json`. Use
  `basaltw agent manifest . --capability workstation` for discovery.
  Verify real builds and captures separately.
- [Setup and refresh](references/setup-and-diagnosis.md#install-and-refresh-tools)
  · [AUR](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/cachyos-install.md#prepare-an-aur-helper)
  · [Remote development](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/cachyos-development.md)

Review [SSH](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/cachyos.md#ssh-access) before setup.
Local setup detects the service. Remote setup needs working SSH and a
non-root sudo account. Preserve key access. Enabling SSH normally selects
private IPv4 access. Enrollment is opt-in and closes on ordinary refresh.
This profile provides neither Debian XRDP nor managed Playwright.

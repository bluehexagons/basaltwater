# Installed skill catalog

[Browse and search locally](agent-skills.md#search-local-guidance) · [Access and diagnostics](agent-skill-access.md) · [Setup and reconciliation](agent-skill-maintenance.md)

## Installed skills

Describe the outcome in ordinary language. Agents can select guidance from
the description and open the relevant procedure. Each link opens the source
entrypoint. The full ID starts with `basaltwater-`. A check mark means included with the
profile's managed catalog. Other cells give the condition for inclusion.
Blank cells mean the profile omits the skill.

| Skill | Use it for | Debian | CachyOS | Ubuntu WSL | Native Windows |
| --- | --- | --- | --- | --- | --- |
| [project-development](../../common/agent_skills/basaltwater-project-development/SKILL.md) | Implement, iterate, verify and publish approved work | ✓ | ✓ | ✓ | ✓ |
| [frontend-design](../../common/agent_skills/basaltwater-frontend-design/SKILL.md) | Design and review user interfaces | ✓ | ✓ | ✓ | ✓ |
| [subagents](../../common/agent_skills/basaltwater-subagents/SKILL.md) | Brief workers, manage isolated edits and evaluate results | ✓ | ✓ | ✓ | ✓ |
| [pull-requests](../../common/agent_skills/basaltwater-pull-requests/SKILL.md) | Open, update, monitor or take over a PR and assess merge readiness | ✓ | ✓ | ✓ | ✓ |
| [code-review](../../common/agent_skills/basaltwater-code-review/SKILL.md) | Review a diff, verify findings or recheck fixes | ✓ | ✓ | ✓ | ✓ |
| [catch-up](../../common/agent_skills/basaltwater-catch-up/SKILL.md) | Resume stale work, check a handoff or retire a task | ✓ | ✓ | ✓ | ✓ |
| [docs](../../common/agent_skills/basaltwater-docs/SKILL.md) | Browse installed guides and search for tasks or exact flags | ✓ | ✓ | ✓ | ✓ |
| [project-adoption](../../common/agent_skills/basaltwater-project-adoption/SKILL.md) | Set up or audit a project's instructions, builds, CI, T3 actions, publishing and cleanup | ✓ | ✓ | ✓ |  |
| [agent-workspace](../../common/agent_skills/basaltwater-agent-workspace/SKILL.md) | Debian worktrees and project memory | ✓ |  |  |  |
| [agent-operations](../../common/agent_skills/basaltwater-agent-operations/SKILL.md) | Readiness, updates, maintenance holds, credentials and privilege | ✓ |  |  |  |
| [agent-tasks](../../common/agent_skills/basaltwater-agent-tasks/SKILL.md) | Independent jobs, goals and receipts | ✓ |  |  |  |
| [deploy-smoke](../../common/agent_skills/basaltwater-deploy-smoke/SKILL.md) | Verify a test deployment | ✓ |  |  |  |
| [shared-assets](../../common/agent_skills/basaltwater-shared-assets/SKILL.md) | Use SMB, SSHFS and Git LFS | ✓ |  |  |  |
| [vm-triage](../../common/agent_skills/basaltwater-vm-triage/SKILL.md) | Diagnose VM pressure and collect support evidence | ✓ |  |  |  |
| [cachyos-workstation](../../common/agent_skills/basaltwater-cachyos-workstation/SKILL.md) | Set up and diagnose the KDE account |  | ✓ |  |  |
| [cachyos-workspace](../../common/agent_skills/basaltwater-cachyos-workspace/SKILL.md) | Use worktrees and notes in the human account |  | ✓ |  |  |
| [cachyos-desktop](../../common/agent_skills/basaltwater-cachyos-desktop/SKILL.md) | Operate KDE applications and approved Wayland input |  | ✓ |  |  |
| [wsl-workspace](../../common/agent_skills/basaltwater-wsl-workspace/SKILL.md) | Use Linux tools from a Windows client |  |  | ✓ |  |
| [windows-workspace](../../common/agent_skills/basaltwater-windows-workspace/SKILL.md) | Use native PowerShell and desktop tasks |  |  |  | ✓ |
| [desktop](../../common/agent_skills/basaltwater-desktop/SKILL.md) | Operate a shared XRDP session | Desktop or RDP |  |  |  |
| [t3code](../../common/agent_skills/basaltwater-t3code/SKILL.md) | Pair, update and recover the Debian service | T3 |  |  |  |
| [cachyos-t3code](../../common/agent_skills/basaltwater-cachyos-t3code/SKILL.md) | Operate desktop or web mode |  | T3 |  |  |
| [web-gateway](../../common/agent_skills/basaltwater-web-gateway/SKILL.md) | Manage HTTPS sites, previews and forwards | T3 or Godot web |  |  |  |
| [godot-web](../../common/agent_skills/basaltwater-godot-web/SKILL.md) | Export, publish and verify a browser game | Godot web |  |  |  |
| [playwright-testing](../../common/agent_skills/basaltwater-playwright-testing/SKILL.md) | Run managed browser checks | Playwright only |  |  |  |
| [browser-testing](../../common/agent_skills/basaltwater-browser-testing/SKILL.md) | Choose between available browser routes | T3 + Playwright |  |  |  |
| [t3-preview-testing](../../common/agent_skills/basaltwater-t3-preview-testing/SKILL.md) | Check collaborative preview and trust | T3 only | T3 |  | ✓ |

- Debian selects **one** browser variant for the configured capabilities,
  or none if both are absent. The standalone desktop step installs desktop
  guidance independently. A browser skill alone supplies no MCP registration.
- [CachyOS](../workstations/cachyos.md#skills-diagnostics-and-boundaries)
  includes desktop guidance even before portal consent. Selected or retained
  managed T3 environments add preview guidance without managed Playwright.
- [Windows](../workstations/windows-first-checks.md) installs preview guidance
  without a browser payload. [WSL](../workstations/windows-wsl.md) uses a
  separate Linux catalog even when the client runs on Windows.
- Check the active session for browser, provider and orchestration tools.
  Skills describe procedures. Installation leaves runtime readiness, desktop
  grants and task authority to their respective owners.

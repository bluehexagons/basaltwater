# Project plans

The [roadmap](roadmap.md) sets priorities. Operator guides describe available
behavior; plans describe remaining work and acceptance. The
[coverage map](testing-coverage.md) records selected checks and gaps, while the
[release matrix](../release-qualification.md) gates an exact release candidate.

The release matrix records the current preview candidate and the evidence
required for stable v2.0.0. See the
[migration guide](../migration-guide.md) for the completed namespace migration.

## Active priorities

| Priority | Current state | Next deliverable |
| --- | --- | --- |
| Shared Debian build/CI host | All three roles compose and share capacity; selected native conversion, mixed work, nested cancellation, drain, saved rerun and reboot pass. | Extend remaining crash, storage, provider-bootstrap and GitHub event/scope qualification. Publishing is later scope. See the [build-host plan](cicd-manifest-reuse.md), [runner plan](github-runner-support.md) and [dated evidence](../testing/evidence.md#shared-debian-build-and-ci-host). |
| Resource-aware optimization | Serial startup, output, artifact I/O, source scanning and CI preparation are improved; the pinned basic-development workload has selected native 1 vCPU / 1 GiB Debian qualification. | Measure further coupled changes before introducing worker ownership, shared budgets or caches. See the [optimization plan](resource-aware-optimization.md) and [coverage limits](testing-coverage.md). |
| Release qualification | Repository checks and selected live workflows exist; they do not qualify the complete candidate. | Run the remaining exact-candidate [release cases](../release-qualification.md#stable-qualification-matrix), including user rename, privilege execution, desktop/browser and supported application paths. |
| V2 compatibility cut | The infra-tools converter is retired and T3 Orchestrator V1 migration is deprecated. | Establish the supported upgrade baseline and stage removals under the [compatibility cut plan](v2-compatibility-cut.md). |
| Agent tool interfaces | Shared request, result, artifact, and job contracts are defined. | Apply the contracts across the Basaltwater-owned agent tool inventory in a single [v2 switch](agent-tool-interface-switch.md). |
| Security configuration | All fourteen findings from the November repository review have fixes on main. The [remediation record](../security-review.md#remediation-record) gives rollout steps and verification by finding. | Qualify managed guest enrollment on Proxmox, workstation privilege changes on their supported hosts and the remaining [deployment checks](security-configuration.md#verification-and-release-qualification). |
| Setup reliability | Firewall entrypoints respect machine capabilities. XRDP jails follow desktop setup and pass configuration validation before restart; resume changes retain pending initramfs rebuild intent. Clean Debian XFCE/RDP installation, selected simultaneous human/peer starts, keyboard/clipboard and frontend/tunnel disconnect recovery pass alongside native service probes. | Qualify further race timing, remaining clients, desktop crashes and setup interruption boundaries; selected workflows do not pass the exact-candidate release matrix. See [authentication hardening](../services/authentication-hardening.md) and [transaction recovery](../operations/transaction-recovery.md). |
| Read-only planning and drift | Domain-specific observations exist, but no general desired-versus-observed plan command. Security collection reports leading retention gaps, preserves unknown intervals and reads packaged numeric/gzip Fail2ban rotations. | Define a stable observation/result contract; qualify remaining security-log continuity and daemon boundaries. See [authentication hardening](../services/authentication-hardening.md). |

## Follow-up work

These areas are not prerequisites for the shared Debian build/CI host.

| Area | Next boundary and owner |
| --- | --- |
| Build retention and recovery | Preserve explicit settlement/pruning/bundle release and stop-and-inspect recovery. Extend the [populated conversion checks](../testing/build-projects.md#populated-six-application-conversion) to interruption and small-filesystem cases, and advance per-owner cleanup and replay-safe record retirement under the [conversion and storage lifecycle plan](build-conversion-storage.md). |
| Deployment secrets | Target-owned runtime binding IDs are implemented for ordinary and selected-builder services. Qualify native delivery and manual rotation/recovery before consumer inventory or a broader secret store. Literal `env_file` remains outside selected-builder scope. See [secret references](deploy-secrets.md). |
| Headscale private networking | Hosting, client enrollment, owned relays, the Web Portal, and managed Unbound are implemented. Use the [setup guide](../services/headscale-setup.md) for operation. Public ACME, additional platforms, and broader recovery remain open in [qualification](../testing/headscale.md#outstanding-acceptance). |
| Proxmox, storage and Gogs | Extend selected same-host recovery to off-host restore; coordinate guest filesystem growth separately from provider disk resize. See [VM/storage work](vm-management-and-lightweight-git-hosting.md). |
| Git and SMB enrollment | Plan independent, repeatable client enrollment by saved server name, optional usernames and server-owned credentials that work across controllers. See the [design and decisions](storage-enrollment.md) and [delivery/acceptance plan](storage-enrollment-delivery.md); the proposed flags are not implemented. |
| Storage scrub triage | Extend the existing single-file panel recovery with bounded batch verify, quarantine and deletion, preserving parity and mirror safeguards. See the [scrub triage plan](scrub-triage.md). |
| Web panel UX and live status | Bounded passive updates are delivered for supported views. See [panel operation](../services/web-panel-overview.md#automatic-status-updates) and the [completion record](web-panel-overhaul.md#completion-and-qualification-record). |
| Web panel TypeScript | The [client conversion](web-panel-typescript.md) is complete. Follow the [build and verification steps](../agents/contributing/checks.md#panel-typescript) when changing browser behavior. |
| Agent, T3 Code and desktop | Follow the [T3 Code](../agents/t3-code.md), [browser](../agents/browser-testing.md) and [XRDP](../workstations/xrdp.md) guides. Use the [coverage map](testing-coverage.md) for selected qualified workflows; additional profiles, enrollment, race timing and crash/recovery cases stay open. |
| Coding providers | Qualify attended native login and turns under the [Claude Code plan](claude-code-integration.md) and the [Antigravity plan](antigravity-integration.md). See [Antigravity CLI setup](../agents/agent-authentication.md#antigravity-cli) for Debian and SSH sign-in. |
| PR, review and catch-up skills | Add universal `basaltwater-pull-requests`, `basaltwater-code-review` and `basaltwater-catch-up` skills, validator checks, `agents/openai.yaml` metadata and a standalone `pr_watch.py` helper for non-T3 watching. See the [PR and review skills plan](pr-and-review-skills.md); not implemented. |
| Ubuntu WSL and Windows | Finish [WSL qualification](ubuntu-wsl-support.md); native [Windows build hosts](windows-support.md) remain planned and outside the current stable-release gate. |
| Windows security | Add bounded read-only checks and a few opt-in native fixes under the [Windows Security Plan](windows-security.md); keep policy management and a Windows privilege broker out of the workstation layer. |
| Basaltide operating system | The [Basaltide project](https://github.com/Basaltide/Basaltide) owns distribution planning, image recipes, and release criteria. |
| CachyOS and mobile | Use the existing [CachyOS profile](../workstations/cachyos.md). Further workstation enhancements and the [mobile proposal](mobile-agent-support.md) are deferred. |
| Audio and video | Develop portable file analysis, bounded Debian production and CachyOS desktop/GPU workflows under the [audio and video plan](audio-video-support.md); Windows is scoped to simple debugging analysis. |
| Games and publishing | Keep [Godot/release bundle scope](game-publishing.md) bounded. Live provider behavior, rendering and automatic public posts remain gated in the [communications plan](game-release-communications.md). |
| Agent-assisted game testing | Start with the [next-cycle plan](game-testing-next-cycle.md) for the current delivery sequence and restart gate. [Capability evidence](game-testing.md), [learning milestones](game-testing-learning.md), and [implementation handoffs](game-testing-handoffs/README.md) support specific tasks. |
| Visual review and tool preflight | Run the Antistatic pilot, repeat on a second renderer and verify two native Blender selections on CachyOS. Gallery and version preflight have portable checks and a Debian Blender smoke. See [visual review recipes](visual-review-recipes.md). |
| Broader recovery | Test restore on another physical host and remaining storage/network failures; use the [roadmap](roadmap.md) and [transaction recovery guide](../operations/transaction-recovery.md). |

## Backlog references

These links preserve context, not a scheduled commitment or a live GitHub issue
status inventory. Define a bounded deliverable before starting:

- [#91: interactive orchestration](https://github.com/bluehexagons/basaltwater/issues/91)
  and [#28: scheduling](https://github.com/bluehexagons/basaltwater/issues/28):
  reuse existing operation ownership rather than adding competing schedulers.
- [#63: secrets](https://github.com/bluehexagons/basaltwater/issues/63):
  follow the deployment-secret plan.
- [#105](https://github.com/bluehexagons/basaltwater/issues/105) and
  [#107](https://github.com/bluehexagons/basaltwater/issues/107): the
  [maintenance supervisor](../operations/maintenance-agents.md) and
  [independent task worker](../agents/agent-tasks.md) exist. Define remaining
  fleet evidence, conversational authority and cost boundaries before broader
  agent automation.
- [#25: multimedia bundles](https://github.com/bluehexagons/basaltwater/issues/25),
  [#83: APT cache](https://github.com/bluehexagons/basaltwater/issues/83),
  [#87: preferences](https://github.com/bluehexagons/basaltwater/issues/87) and
  [#100: Akaunting](https://github.com/bluehexagons/basaltwater/issues/100):
  establish scope and an operation/recovery owner.

The reported [Arch certificate script failure](https://github.com/bluehexagons/basaltwater/issues/111)
and [unavailable-tool controls](https://github.com/bluehexagons/basaltwater/issues/112)
are resolved. Native Arch userland checks cover generated POSIX/fish enrollment
commands; automated panel checks cover installation-aware navigation, diagnostics
and action guards. Full CachyOS desktop and client-browser trust qualification
remain separate; see the [coverage map](testing-coverage.md).

## Keeping plans useful

Update status, next actions and acceptance in place. Link detailed contracts
instead of duplicating them. Keep commands, revisions, raw evidence and progress
chronologies in private work records; do not append change logs to plans.
GitHub issues own discussion, operator guides own usage, and the coverage map
owns qualification limits.

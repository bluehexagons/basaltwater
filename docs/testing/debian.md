# Debian and Proxmox testing status

Selected Debian 12/13 VM, LXC and standalone Proxmox workflows are recorded
below. See the [status legend](README.md#status-legend),
[coverage map](../plans/testing-coverage.md) and
[stable matrix](../release-stable-matrix.md) for the exact-candidate gate.

## Debian guests and services

| Feature | Status | Evidence | Major remaining boundary |
| --- | --- | --- | --- |
| Owner-reported server and coding-VM reruns | 🟡 **Partial** | 2026-11-01 report: selected web, storage/service, `agent_code_vm` and runner setup commands; starting an initially stopped coding VM explicitly succeeded | Basic setup only; individual tools/services, registration/jobs and recovery were not separately qualified; see [selections](evidence.md#owner-reported-stack-setup-rerun) |
| Debian server and agent setup | 🟢 **Labbed** | Fresh setup, rerun and reboot | Other profiles, option combinations and exact candidate |
| Shared XFCE/XRDP desktop | 🟢 **Labbed** | Setup, concurrent starts, input, clipboard and reconnect | Additional clients, crash/interruption and release matrix |
| Browser installation | 🟡 **Partial** | Debian package failure, repair and retry; automated selection | Graphical startup and other installers/platforms |
| Firewall, jails and initramfs | 🟢 **Labbed** | Selected setup and component failure/retry | Runtime failures, power loss and hibernation |
| AppArmor | 🟡 **Partial** | Packaged service failures, repair and policy preservation | Full setup, boot transitions and interrupted reload |
| Compressed swap | 🟡 **Partial** | Real zram devices and component failure/recovery | Native zswap controls, reboot and pressure |
| Security event retention | 🟡 **Partial** | Logs, rotation, gaps and live monitor components | Continuous daemon behavior and power loss |
| Agent tools and tasks | 🟢 **Labbed** | Selected enrollment, managed skills, task/goal flows | Other providers and longer interrupted runs |
| Approval and admin jobs | 🟢 **Labbed** | Selected approval/refresh; real leaf-package upgrade/no-op, index failure/lock wait and task/service preservation. Owned signed packages add conffile conflict/restart and a failed post-install hook, retained half-configured state, independently approved recovery and no-op; see [recovery scope](evidence.md#admin-failed-maintainer-hook-and-recovery) | Distribution service/kernel packages, broader hook failures and uncertain/power-loss boundaries |
| mDNS and automatic updates | 🟡 **Partial** | Packaged services and timer handoff failure/retry components | Full setup, remote discovery and scheduled upgrades |
| Sync and PAR2 | 🟢 **Labbed** | Selected mirror, mount guards and repair; controlled failures | Hard-mounted network storage and power loss |
| Btrfs | 🟢 **Labbed** | Single-device setup, rerun, reboot and read-only native scrub; 2026-11-08 installed counter/status export and rendering, plus native quarantine with external parity. See [scope](evidence.md#storage-triage-and-native-filesystems) | Scheduled native scrub, faulted/partial-device observations and multi-device/subvolume support; single-copy data cannot self-repair |
| Linux filesystem observations | 🟢 **Labbed** | 2026-11-08: real ext4/Btrfs/XFS mount modes, escaped spaces, read-only bind and offline-seeded ext4 error history through the installed exporter and HTTPS panel | Other types and live ext4 I/O failures remain unqualified. The guest kernel lacks online XFS scrubbing; no native repair is started by the panel |
| Samba and Syncthing | 🟢 **Labbed** | SMB3 access/reconnect and two-peer synchronization | Other client OSs, hard mounts and relay/discovery |
| Shares & Data management | 🟢 **Labbed** | Installed HTTPS, independent approvals and root workers cover account/share and mirror lifecycles, catalog scope/pagination/drafts, verify/restore/repair/accept, race refusal, setup exclusion and reboot persistence. Selected installed Chromium/Firefox navigation/forms/layout pass with isolated CA trust. Full `agent_vm` setup, public refresh and reconciled populated rerun preserve declarations, controls, identities, auth and bytes. On 2026-11-08, selected verify/quarantine/delete batches, durable results, mirror protection and reboot pass; a staged-recovery identity fix permits separately approved restoration after repair failure. See [revision boundaries](evidence.md#shares-and-data) and [triage scope](evidence.md#storage-triage-and-native-filesystems) | No new browser run for triage. Shared preview trust, native Firefox ESR, other full-profile combinations and interruption/power-loss boundaries remain open |
| Gogs and mirrors | 🟢 **Labbed** | Git/LFS, rerun, reboot and same-host restore | GitHub transport and off-host recovery |
| HomeBox | 🟢 **Labbed** | Loopback API and selected upgrade, plus RC 6 mounted browser, WebSocket, archive restore and reboot | Public TLS, replacement host and upgrade rollback |
| Web deployment | 🟢 **Labbed** | Selected Go, Node and SPA/API workflows, rollback and same-host recovery | Fresh tunnel and ACME setup, off-host restore and power loss |
| Selected builder | 🟢 **Labbed** | Enrollment, delivery, refresh and multi-application workflows | More failure boundaries and unsupported interpreter services |
| Selected-builder rollout with Cloudflare | 🟣 **Deployed** | Owner-reported in-place staging conversion and existing production tunnel. Eight public entry pages and service health URLs returned HTTP 200 on 2026-12-02 UTC. See the [rollout evidence](build-projects.md#existing-web-targets-and-cloudflare-ingress) | Exact deployed revisions, browser and game behavior, first-time tunnel setup and DNS publication |
| Runtime secret bindings | 🟢 **Labbed** | Native components at `94477d18`: real systemd delivery, build/account isolation, manual rotation/rollback, retained refresh, verified loopback HTTPS and reboot. At `eacbfd23`, managed target enrollment, actual controller-client SSH delivery, forced-command shell refusal and post-reboot status pass; see [scope](runtime-bindings.md) | Full selected-build controller setup with a remote worker, public ingress, interrupted activation, concurrent administrator edits and power loss |
| Builder retention/recovery | 🟡 **Partial** | Component and automated settlement, pruning and lost-acknowledgement guards | Further crash/power-loss boundaries; no automatic collection |
| GitHub runner | 🟢 **Labbed** | CLI registration, allowed dispatch, denied rerun/drain, nested build/cancellation and registered reboot at `550e8f7f`; selected guardian/managed-worker SIGKILL recovery. Real allowed pushes and same-repository PR opening/synchronization/reopening at `08c41ccb` complete nested builds; unsupported closure runs zero steps. See [event scope](evidence.md#real-github-event-follow-up) | Organization/group, registered multi-repository execution, fork/bot and additional actor/author cases, expired-token/panel enrollment and other process-loss/acknowledgement timings remain open |
| Combined build/CI host | 🟢 **Labbed** | Registered-runner conversion, mixed capacity, nested scheduling, drain, selected SIGKILL recovery and bounded scratch ENOSPC. Fresh provider provisioning, saved-role rerun/reboot and nested/SSH/webhook delivery passed at `08c41ccb`; see [scope](evidence.md#fresh-provider-bootstrap-and-shared-host) | Other image/account configurations, public ingress, further crash/acknowledgement timings, retained-store/physical host exhaustion and power loss remain unqualified |
| Web panels | 🟢 **Labbed** | Selected setup/auth and component lifecycle/recovery; browser fixtures | Full removal/interruption, additional browsers and native console |
| Managed user rename | 🟢 **Labbed** | Selected identity, home and recovery cases | More interruption points and application-specific migration |
| Resource-constrained development | 🟢 **Labbed** | Selected 1 vCPU / 1 GiB Debian workload | Full suite, browser and other platforms at that floor |
| Desktop development and visual checks | 🟡 **Partial** | Debian 13 software GLX, small Blender CPU render and XRDP edit/save fixture. Official Blender 5.3.1 install, Draco export and software-drawn window from bare Debian 12 and 13 package trees, plus a CPU render and an update from 5.2.6 on Debian 13. At `3f0b0a58`, setup's install step also replaced Debian's package, rendered and passed a compressed glTF round trip in clean Debian 12 and 13 containers. A setup rerun on a Debian 13 desktop VM at `d604fe41` replaced Debian's 4.3.2 and scheduled updates. Menu launch, edit, save and background reopen of the saved file passed over XRDP | Native GPU/display, audio, Wayland, full project images and a scheduled Blender update |
| T3 Code and provider workflows | 🟡 **Partial** | Selected enrollment and task checks; additional T3 components | Exact-candidate install, pairing, migration and complete live workflow |
| Game publishing and external alerts | 🟡 **Partial** | Automated checks or selected observations | Full publishing and external-provider paths |

## Proxmox host and guest operations

These host features are separate from Debian guest profile results. Earlier
detailed host checks cover one physical node; the owner also reports two basic
`server_proxmox` setup reruns. Neither establishes cluster qualification.

| Feature | Status | Evidence | Major remaining boundary |
| --- | --- | --- | --- |
| Owner-reported host setup reruns | 🟡 **Partial** | Two commands with LAN allowlists and restart/wait selections, including panel/TLS and webhook variants | Basic setup only; panel features, actual restart occurrence, preservation and failure recovery were not separately reported |
| Setup repair and management CLI | 🟢 **Labbed** | Saved public patch completed 21 steps and recovered an interrupted panel operation; installed `basaltw --help`, update preview and busy-lock refusal passed | Fresh complete host installation, package-changing upgrade and interrupted host upgrade remain unqualified |
| Proxmox panel identity and authentication | 🟢 **Labbed** | Automated root payload regression; native isolated Nginx accepted generated root auth and rejected another user/anonymous access; actual panel accepted the operator credential over verified TLS on 2026-11-01 | Isolated auth is component evidence; public password-replacement flow and interrupted auth replacement still need native qualification |
| Proxmox cached inventory and exporter | 🟢 **Labbed** | 2026-11-01: native inventory comparison, two unattended exports with future rearm, host-local verified HTTPS/filter/auth checks and actual worker namespace isolation. Owned current-component units qualify interruption, retained snapshot, recovery and removal; see [scope](evidence.md#proxmox-inventory-and-exporter) | Intermittent controller partial-body timeouts reproduced with TCP retransmissions remain unresolved; interactive browser/native console, multi-node and public full-host setup/teardown remain unqualified |
| Guarded host maintenance | 🟡 **Partial** | Installed updater and cleanup succeeded with no package upgrades available; update preview and maintenance-lock exclusion passed | No package-changing transaction or Admin-triggered power action was exercised |
| VM lifecycle | 🟢 **Labbed** | Provision, clone, snapshot, backup and same-host restore | Off-host recovery, multi-node and EFI/TPM variants |
| LXC suspend | 🔴 **Failed** | Live CRIU attempt failed | Suspend remains unqualified |
| Storage and networking guards | 🟢 **Labbed** | Selected capacity, mount and access checks; automated tests | HA/Ceph, management isolation and interrupted upgrades |
| USB SSD test-pool activation | 🟢 **Labbed** | 2026-11-01: existing ext4 mounted by UUID, pool enabled with mount-point guard, temporary 1 MiB fsynced write/read hash passed; guest configurations/states and existing disk retained | New mount declaration has not been reboot-qualified; no endurance, physical disconnect or power-loss qualification |
| Local browser kiosk | 🟡 **Partial** | Debian VM lifecycle and browser/input component checks | Full Proxmox profile and physical display/input |

## Next checks

Use the [bounded continuation procedure](continuing.md). Priority cases include
off-host restore, interrupted setup and exact release verification. Extend desktop
checks to input deadline/revocation under real user control, mixed clients and
interruption. The Debian xdotool adapter still needs qualified owned-key release
before supporting holds. Retain the native LXC suspend failure, unrun cluster
and kiosk cases, and incomplete controller transport separately.

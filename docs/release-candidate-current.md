# Transitional preview and candidate evidence

[`v2.0.0-rc.7`](https://github.com/bluehexagons/basaltwater/releases/tag/v2.0.0-rc.7)
is the final transitional prerelease (`2.0.0rc7`). Select it with
`basaltw channel v2.0.0-rc.7`. It preserves the pre-cut T3 service behavior
and [V1 migration guidance](https://github.com/bluehexagons/basaltwater/blob/v2.0.0-rc.7/docs/agents/t3-service.md#orchestration-v2-thread-migration).
Its commit is `5d3f0b2a63837baad86e06d5ac27755a7a165fab`.
[Release CI](https://github.com/bluehexagons/basaltwater/actions/runs/50663841758)
passed on Debian Trixie with Python 3.11 and 3.15. The public wheel matched the
tested CI artifact and passed an isolated launcher check. The public source
archive matched the tagged installer, package metadata, CLI, T3 setup and
recovery guide.
For older Basaltwater layouts and incomplete infra-tools cutovers, follow the
[pinned recovery guide](migration-guide.md). Finish any required recovery and
verify the resulting state before moving to a post-cut build.

Use RC 7 for new pre-cut upgrade fixtures. The live results below are from
RC 6. The [stable matrix](release-stable-matrix.md) tracks exact-commit
qualification for v2.0.0.

## Post-cut upgrades

- Replace installer `--ref` with `--channel`. Unset `BASALTWATER_REF` and
  use `BASALTWATER_CHANNEL` to select a channel through the environment. Use
  `dev` for the former `main` alias and `branch-<name>` for a named branch.
  The installer refuses an old input before prerequisites or source changes.
- Replace setup or patch `--no-restart` with `--no-auto-restart`. Saved setup
  already uses the current option when constructing commands.
- `--blender` on Debian now installs the [official release](workstations/blender.md)
  and removes Debian's package. On an ARM host with `--blender` in its saved
  setup, pass `--no-blender` in the next setup run.
- Recovery and maintenance modules moved into packages. With `python3 -m`, use
  `lib.builds.setup_recovery`, `lib.builds.setup_history`,
  `lib.builds.controller_storage`, `lib.builds.storage_maintenance` and
  `lib.headscale.maintenance_cli`. Run from the appropriate checkout or installed
  environment and finish a recovery with the release or source revision that
  printed its command.
  Follow the [build recovery](services/deployments-selected-builder.md#retry-a-build-or-stage-on-the-same-target)
  and [Headscale recovery](services/headscale-recovery.md) guides for prerequisites.
- Run the same release or clean source revision on controllers, builders and
  deployment targets. Preview commits can share a package version. Update
  builders first. Selected-builder setup warns when imports prevent its target
  artifact-capacity or builder worker-status probe. A Proxmox rolling update
  similarly warns when its release-check imports fail; the node checks before
  updating. These probes do not compare version numbers. Check provenance as
  described in the [selected-builder guide](services/deployments-selected-builder.md#build-on-a-saved-builder).
  Filesystem and remaining capacity checks still apply. A delivery retry needs
  the release or source revision that started the setup.
- If an infra-tools cutover left a converted checkout without the managed
  installer marker, install RC 7 over it before moving to a post-cut build.
  Follow the [pinned recovery guide](migration-guide.md).

## Prior candidate results

[`v2.0.0-rc.6`](https://github.com/bluehexagons/basaltwater/releases/tag/v2.0.0-rc.6)
is commit `da80bbb88e83f7c6d209512f559a4c93e939ef2a` and package
`2.0.0rc6`. [Release CI](https://github.com/bluehexagons/basaltwater/actions/runs/44431091057)
passed on Debian Trixie with Python 3.11 and 3.15. The published wheel matched
the CI artifact and passed isolated Python 3.13 installation and launcher checks.
The source archive matched the tagged installer, metadata and setup code.

| Case | Selected result |
| --- | --- |
| REL-01, REL-02 | Debian 13 controller fresh install, RC 5 upgrade with private state preserved, `dev` switch and exact-tag return passed. `stable` selected historical `v0.2.0` and refused activation. |
| INS-01, INS-03 | Fresh Debian 13 `agent_vm` and `server_web` LXC passed reboot checks. Agent VM interruption during APT retained the guard, blocked rerun and allowed inspected recovery. The VMID/capacity preflight refused before creating a guest or cloud-init snippet. Provider login was disabled in the agent fixture. |
| USR-01 | An independent SSH admin renamed the managed LXC user and resumed a second rename interrupted during login and home cutover. IDs, data, saved setup, SSH and timer survived reboot. |
| BRW-01 | All 100 Chromium and Firefox cases passed with Guacamole. Native Firefox ESR passed panel, pairing and approval checks. A disposable native profile rejected the installed gateway before verified CA import and reached it afterward. |
| SEC-01, SEC-02, TLS-01 | A real audited event passed on Debian 13 `server_web`. Missing sources preserved cursors, retention gaps survived later healthy scans, and panel/CLI trust reports agreed for the five cases. |
| STO-01, STO-02, STO-03 | Proxmox-backed NAS with writethrough cache passed authenticated SMB, mount failure, service recovery and parity-protected restoration. Interrupted disk addition retained a guard. After inspected recovery, setup reused the added volume, filesystem and file, preserving original identities through reboot. |
| APP-01 | Mounted HomeBox passed login, inventory, attachments, WebSocket and archive restoration of data and metadata. Public HTTPS and upgrade rollback remain open. |

The [stable matrix](release-stable-matrix.md) records remaining scope and requires
new evidence on the exact final candidate.

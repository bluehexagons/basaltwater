# Basaltwater v2 compatibility cut

The upgrade boundary for `v2.0.0` starts from recent
Basaltwater installations that already use durable `/var/lib/basaltwater`
state and current saved setup. T3 qualification starts with fresh installations
and existing Orchestrator V2 installations. Choose the oldest supported
Basaltwater revision after checking the layouts and records still in use. Record
the full source commit and starting layout for each upgrade fixture because
multiple development revisions report the same package version. Use RC 7 for
the repeatable preview fixture and include a recent target setup snapshot. RC 7
is the last prerelease before the compatibility cut.

## Compatibility changes

| Surface | Cut at V2 |
| --- | --- |
| infra-tools namespace cutover | The top-level `basaltw migrate` command has been removed. Use the [pinned recovery guide](../migration-guide.md). Setup and the installer still refuse old namespaces, runtime-relative state, retired saved policies and incomplete journals. |
| Install recognition after namespace conversion | The installer no longer treats an adjacent migration archive as proof of a managed checkout. Use the [RC 7 handoff](../migration-guide.md) for a converted checkout that still lacks the managed marker. |
| T3 Orchestrator V1 import | Managed Debian and CachyOS web setup and startup refuse V1-only or ambiguous state. Debian doctor reports the same refusal before repair or activation. Debian startup also rejects a conflicting `T3CODE_HOME` in the effective service environment. A valid V2 database can coexist with retained V1 files. The historical procedure lives in the [transitional release](https://github.com/bluehexagons/basaltwater/blob/v2.0.0-rc.7/docs/agents/t3-service.md#orchestration-v2-thread-migration). |
| CachyOS web rollback | Recovery restores the previous unit and runtime. Units from before web data was isolated stay disabled after rollback. Current isolated units still restart when their runtime passes database preflight. |
| T3 activity detection | The [workload detector](../../lib/agent/activity.py) queries V2 only. Open V1 state uses the existing unknown-workload restart deferral. A closed archive has no bearing on activity. |
| Installer and setup aliases | The installer rejects `--ref` and `BASALTWATER_REF`. Setup rejects `--no-restart`. Tracked installer callers already use channels, and saved setup emits `--no-auto-restart`. See the [replacement inputs](../release-candidate-current.md#post-cut-upgrades). |

## Candidates that need usage evidence

| Surface | Decision before removal |
| --- | --- |
| Root T3 service conversion and old portal bridge | [T3 setup](../../common/t3code_steps.py) still converts `basaltwater-t3code.service` and removes old wrappers, PATH entries and Connect restart units. Inventory service and helper ownership on representative current installations before removing cleanup. Replace any needed conflict check with an early refusal and a link to the pre-cut procedure. Check service launcher protocols and npm/standalone layouts separately from the conversation protocol. A V2 installation can still use an older launcher or runtime layout. |
| Writable system checkout | The [installer](../../install.sh) still quarantines writable Basaltwater checkouts. Keep the quarantine path until every supported base uses protected source. Keep conversion of a current target setup snapshot to a managed checkout through [Debian refresh](../../lib/refresh.py). |
| Older build services and XRDP layouts | [Build services](../services/build-systems.md#migrate-retired-installations) and [XRDP](../workstations/xrdp-recovery.md) still distinguish old installations and live services. Verify each supported baseline before cutting a converter. Preserve checks that prevent a second worker or service from starting beside a running one. |
| Legacy Godot game publications | [Gateway setup](../services/internal-web-publishing.md) still moves owned snapshots from `/games/` to `/sites/`. Verify that enrolled publishers have no pending snapshots and that their replacement publications are reachable before removing the converter and its temporary compatibility route. |

## Upgrade behavior to preserve

- Keep recent controller, target and setup snapshot upgrades, saved setup/cache,
  credentials, worktrees, and service and notification policy. Current
  `basaltwater-v1` and `basaltwater-system-v1` installer markers identify formats
  still written by the installer.
- Keep task state and receipts readable, including the existing [task store's
  handling of V1 records](../../lib/agent/tasks.py) and uncertain usage. Recent
  code can leave an old file on disk until an operation writes it. Keep the
  [agent interface switch](agent-tool-interface-switch.md#existing-files) separate
  from stored-file schema decisions.
- Preserve durable disk serials, filesystem UUIDs and LVM identities even when
  names predate Basaltwater. Keep Proxmox guest migration, managed user rename,
  operation ownership, rollback and explicit recovery. [Disk setup](../../common/storage_steps.py),
  [Guest migration](../operations/proxmox-placement.md#migration),
  [Recovery](../operations/transaction-recovery.md)
- Preserve T3 V2 histories, attachments, credentials, pairing, active work and
  upstream schema updates within V2. Leave V1 copies and sidecars intact. Keep
  launcher compatibility and retained-runtime recovery for supported bases.

## Sequence

1. Inspect recent controller, Debian target and T3 state read-only. Record the
   oldest observed layout in each role, history and service schemas, the
   effective T3 data directory, outstanding operation markers and any remaining
   old callers. Use redacted summaries. Select a pinned pre-cut source revision
   whose documentation and recovery commands are still accessible. List any
   newly deprecated inputs and their replacements in preview notes.
2. Land the release changes in small commits before cutting the final candidate.
   Remove the retired CLI and archive the T3 procedure. Add the managed T3
   refusal before updater or service actions can open old data. Resolve the
   state location using the same managed service configuration as startup.
   Permit a verified fresh or V2 layout. Refuse V1-only, unreadable and ambiguous
   layouts with a recovery hint. T3's independent native tools own their own
   import behavior.
3. Drop a conditional converter or alias only after checking its callers and
   proving the oldest supported starting layout bypasses it. Publish the
   supported starting states, removed entry points and replacement commands in
   the candidate notes. Link the pre-cut recovery path from refusal messages.
4. Qualify the exact final commit before pushing the tag. Use the existing
   [release preflight](../release-qualification.md#prepublication-verification)
   and record results in the [stable matrix](../release-stable-matrix.md).

## Acceptance

- With temporary fixtures, exercise fresh T3 state, V2-only state, V2 state
  alongside retained V1 files, V1-only state, and unavailable or inconsistent
  state. For a refusal, verify that the service or updater was never invoked and
  that T3 files, modes, service state and existing markers were preserved.
  Exercise activity and restart deferral with an active V2 workload and an
  unsupported live layout. For any installer inputs selected for removal,
  verify an actionable failure with no fallback channel.
- On disposable Debian VMs and supported LXC, upgrade from the selected recent
  baseline and rerun setup. Cover current controller and target upgrades, target
  snapshot refresh, current service and timer health, mixed disk identities,
  and interrupted setup recovery. Compare representative private contents,
  ownership, modes, task IDs, and schedule state with the baseline.
- Confirm fresh T3 V2 startup and a supported V2-to-V2 update with existing
  history, attachments, pairing and restart readiness. Exercise the packaged
  skills and CLI, and verify that removed migration instructions and commands
  are absent from active help and installed guidance. Bare-metal checks remain
  deferred. V1-only fixtures establish safe refusal for the new release.

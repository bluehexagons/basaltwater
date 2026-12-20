# Tested workflow examples

These examples use fictional targets. Inspect the corresponding [test scope](README.md)
and the linked operating procedure before running a case on disposable data.

## Debian server and shared desktop

🟢 **Labbed:** selected workflow; crash and interruption cases remain open.

Selected clean Debian 13 `server_lite` setup with XFCE and RDP, populated rerun,
reboot, client input/clipboard and reconnect passed. Desktop crash, interrupted
setup and the complete release case remain open. The
[XRDP guide](../workstations/xrdp.md) describes setup and client checks.

```bash
basaltw setup server_lite 192.0.2.10 operator --desktop xfce --rdp --dry-run
```

Substitute a reachable disposable target and review the generated plan before
an actual setup. Follow the guide's authentication and networking instructions.

## Build on one machine, deploy on another

🟢 **Labbed:** selected builder and deployment workflows.

Selected Debian VM checks covered builder enrollment, Node/static and Go builds,
artifact delivery, rerun, target refresh with the builder offline and retained
application data. ACME and power-loss behavior remain open.
The [single-site builder walkthrough](../examples/builds/homelab-build-test.md)
contains a fictional two-command provisioning example and HTTP verification;
the [multi-application walkthrough](../examples/builds/homelab-local-builder.md)
adds example manifests and SSH source restrictions. These adapted examples are
not a claim that those exact fictional endpoints were tested.

🟣 **Deployed:** the owner reported an in-place staging conversion and a working
production beta route on an existing Cloudflare tunnel. Eight public HTTPS
entry pages and service health URLs returned HTTP 200 on 2026-12-02 UTC.
See the [rollout scope](build-projects.md#existing-web-targets-and-cloudflare-ingress).

Start with a [selected-builder dry run](../services/build-operations.md#switch-an-existing-source-built-target)
and review target storage and builder admission before applying the deployment
list. With `--cloudflare`, use the
[origin, ingress, and public HTTPS checks](../services/cloudflare.md#verify-public-routes-after-setup)
after setup. Include retained hostnames and shared subpaths in the checks.

## Storage and service recovery

🟢 **Labbed:** selected storage and same-host recovery; off-host recovery remains open.

Selected checks covered Btrfs setup/rerun/reboot, Samba and Syncthing exchange,
Gogs Git/LFS, HomeBox API backup/restore and same-host guest recovery. Follow
the [storage procedures](../storage/storage-operations.md), [Gogs guide](../services/gogs.md)
or [HomeBox guide](../services/homebox.md) for the relevant workflow. Verify
restored data and service behavior; same-host restore is not off-host recovery.

## Proxmox maintenance and setup repair

🟢 **Labbed:** selected saved patch and CLI/auth checks; package-changing upgrades remain open.

A saved public Proxmox patch recovered the interrupted panel setup and completed
all 21 steps. Installed CLI help, an update preview and refusal under an occupied
maintenance lock passed. Before/after checks preserved guest states, running
processes, configuration, network/storage policy and existing panel auth. The
installed updater found no packages to upgrade. Follow
[Proxmox troubleshooting](../operations/proxmox-setup-troubleshooting.md) for the
root-identity and missing-command fixes; this does not qualify a fresh host
installation or the complete public password-replacement flow.

The separately authorized USB test-pool activation mounted existing ext4 by UUID,
retained the mount-point guard and passed a temporary 1 MiB write/read hash check.
It started no guests and reformatted no data. This establishes bounded availability,
not endurance or survival of a subsequent reboot with the new mount declaration.

## Shares & Data approvals and recovery

🟢 **Labbed:** selected installed panel, separate approvals and storage workers.

Installed HTTPS forms, a separate approval identity and actual root workers
exercised Samba accounts and shares, mirrors and PAR2 recovery. Selected installed
Chromium and Firefox checked navigation, filtering and review. A public
`agent_vm` refresh, setup rerun and reboot preserved reconciled declarations.
Use the [evidence scope](evidence.md#shares-and-data) and
[operator procedure](../services/shares-data.md), with a non-root guest operator
and a separate approval service. Other profiles, wider client trust and setup
interruption still need qualification.

## Native Windows project tasks

🟢 **Labbed:** selected installed task submission, output and waiting; fresh
installation and physical application QA remain open.

From PowerShell 7, use the native launcher with a local disposable project:

```powershell
basaltw desktop develop --help
basaltw desktop develop doctor --project C:\work\sample
basaltw desktop develop exec --project C:\work\sample -- node.exe build.mjs
basaltw desktop develop wait TASK_ID --timeout 120
basaltw desktop develop logs TASK_ID
```

Use the returned task ID. `exec` uses the requested executable; `develop node
NPM_SCRIPT --project PATH [-- NPM_ARGS...]` instead selects an installed project
runtime and runs a named npm script. The live disposable probe verified literal
argv, task environment, late output beyond the cap and failure propagation.
Caller wait timeout returns 124 and leaves the task running; a settled task
failure returns 1 with the authoritative receipt. Earlier real tasks also
qualified cancellation cleanup. See the [rollout scope](evidence.md#native-windows-workstation-and-tasks)
and [desktop/task guide](../workstations/windows-desktop.md#supervised-project-tasks).
These illustrative build commands were not themselves the test workload.

## Offline developer checks

🟡 **Partial:** automated coverage; commands do not qualify live installations.

From a prepared development environment, choose the scope for the change:

```bash
make check-fast
make test SUITE=web
make check-ci
```

The fast loop, selected suites and full CI-equivalent run have different
coverage and costs. See [contributor checks](../agents/contributing/README.md#standard-checks)
and [browser qualification](../agents/browser-testing.md). Do not run the full
suite twice on unchanged source merely to repeat overlapping checks.

# Proxmox and USB storage qualification

## Proxmox setup and maintenance

At `a4400a78`, saved public patch recovered an interrupted panel setup.
Installed maintenance preview and busy-lock refusal passed. Verified HTTPS
accepted the expected credential. An isolated Nginx fixture covered generated
root auth; full password replacement, fresh host setup and package-changing
host upgrades remain open.

## Proxmox inventory and exporter

On a standalone host, collector/renderer modules matching `ece5e5bc` passed
native inventory comparison, unattended export/rearming, private cache access
and host-local verified HTTPS. Owned units passed collector interruption,
retained snapshot, guarded removal and recovery. Component probes covered detail
rotation under the running-guest limit without changing the installed timer.

Controller-origin partial-body timeouts remain unresolved. Native console,
complete interactive browser, multi-node/HA/Ceph and production teardown
require separate checks.

## Guest lifecycle

Native VE 9.3 LXC passed create, inventory, start, health, graceful shutdown and
removal. QEMU clone and start passed separately, but guest-agent loss led to
graceful shutdown timeout. Qualify cloud-image provisioning with reserved static
address, guest SSH and clean provider shutdown on the same fixture.

## USB storage

Existing ext4 was mounted by UUID and its image pool enabled with the mount-point
guard. A temporary fsynced write/read passed. Reboot with the new declaration,
physical disconnect, endurance and power loss remain open.

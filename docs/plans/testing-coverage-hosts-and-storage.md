# Host and storage test coverage

[Coverage index](testing-coverage.md)

| Area | Selected coverage | Remaining qualification |
| --- | --- | --- |
| Proxmox guests | Provisioning, reboot, lifecycle, resources, clones, snapshots, storage moves and same-host restore. | Off-host recovery, reverse moves, EFI/TPM, template retirement and LXC suspension. [Proxmox tests](../testing/evidence-proxmox.md) |
| Proxmox host | Saved public patch preserves guest identities and existing authentication. Native inventory and timer probes cover authenticated local HTTPS, isolation, safe query interruption and removal. | Fresh full host install, password replacement, multi-node, browser/console, controller transfer timeouts and interruption. [Exporter evidence](../testing/evidence.md#proxmox-inventory-and-exporter) |
| Host storage | Selected capacity, local orphan protection and mounted USB-backed storage checks. | Boot persistence of the observed USB pool, multi-node storage, physical disconnects and power loss. [Storage testing](../testing/evidence-storage.md) |
| mDNS and APT | Native Avahi enablement and checked stops. Isolated systemd fixtures verify APT timer handoff, refusal, retry and policy preservation. | Full setup, remote hostname resolution, scheduled package-changing updates and interruption. |
| Sync and PAR2 | Native parity verification, logical-damage repair, selected CIFS failure/retry and reviewed staged recovery. | Hard-mounted CIFS, other network filesystems, mount changes during scrub and power loss. A failed mirror can still apply unrelated deletions. |
| Btrfs, ext4 and XFS | Native single-device Btrfs setup/rerun, checksum observation, completed scrub records, ext4 and XFS mount observations, and same-filesystem quarantine. | Native XFS online scrub, multi-device Btrfs and faulted device observations. Single-copy Btrfs cannot self-repair. [Storage evidence](../testing/evidence.md#storage-triage-and-native-filesystems) |
| Samba and Syncthing | SMB3 access/encryption, selected CIFS reconnect, and two-peer exchange, conflict and restore workflows. | Native Windows/macOS SMB, hard mounts, Syncthing GUI and relays/discovery. |
| Shares & Data | Approved Samba and mirror workflows, restore and verify, themed Chromium/Firefox forms, populated rerun and reboot. Native worker tests cover selected batch disposition and stale identities. | Browser triage, preview CA trust, additional profiles, interruption and off-host recovery. [Operator guide](../services/shares-data-findings.md) |
| Gogs and Git mirrors | HTTPS/SSH Git, LFS, access control, same-host recovery and selected mirror transfers. | Actual GitHub permissions, off-host recovery and database migration rollback. |
| HomeBox | Native Debian loopback/API lifecycle, populated backup/restore, tested patch upgrade and reboot, and stop refusal. | Browser/WebSockets, public TLS, separate mounts, off-host recovery and scheduled updater behavior. |

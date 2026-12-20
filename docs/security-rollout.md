# Apply security updates to existing setups

Update the controller, then refresh the affected target using its saved setup
when you are ready to apply service changes. See
[saved setup operations](operations/operations.md#patch-and-redeploy) for
prerequisites and recovery.

| Existing setup | Action and check |
| --- | --- |
| Proxmox guests | Confirm the enrolled host key before replaying setup. Hosted enrollment obtains the guest key through authenticated Proxmox management; VMs need a working QEMU guest agent. Resolve conflicting pins through [guest key rotation](operations/ssh.md#proxmox-guest-host-keys). Use the [verified Debian image catalog](reference/machine-types.md#provisioning-a-proxmox-vm) for newly provisioned guests. |
| Saved credentials | Bind legacy Git, SMB and Gogs logins to their intended service and destination before replay. [Credential migration](agents/credentials.md#migrate-unbound-credentials) |
| Panel and T3 pairing routes | Rerun saved setup to regenerate proxy configuration and reconcile source restrictions on managed aliases. Confirm access from the intended client and review existing logs, backups and exports for credential exposure. Rotate affected credentials if exposure is suspected. [Protected upstream ports](services/internal-web.md#protected-upstream-ports) |
| Panel storage recovery | Rerun panel setup to install the local recovery service. Verify the intended operator can review and submit a file disposition. [Panel recovery guide](services/shares-data-findings.md) |
| Static deployments | Allow space for a private release snapshot. Regenerate managed Nginx configuration and verify the site through its actual root or nested route. [Static deployments](services/deployments.md#static-site) |
| Gogs or HomeBox service data | Relocate independent child mounts outside the service tree before setup, backup or restore. If recovery has stopped, retain its backup and maintenance marker until the layout is corrected. [Gogs](services/gogs.md) · [HomeBox](services/homebox.md) |
| Workstation privileges | Verify installer-owned components before applying CachyOS SSH changes, and use the documented service repair for Windows Sunshine. [CachyOS](workstations/cachyos.md) · [Windows Sunshine](workstations/windows-sunshine.md) |
| Private HTTPS receivers | Configure trust for the receiver CA and verify the hostname during delivery. [CA enrollment](services/notifications.md) |

The [security qualification plan](plans/security-configuration.md#verification-and-release-qualification)
lists remaining platform checks.

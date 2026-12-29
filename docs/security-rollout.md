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

## Updating a restricted homelab

Apply changes to one machine first. Keep console access or a second verified
SSH session until you have tested fresh logins. A controller upgrade alone
leaves target services, issued credentials and established sessions in place.

### Before refreshing

- Remove legacy GitHub login imports from automation. Use a target login or
  an explicitly selected, expiring repository credential. Check old guests
  for saved tokens and revoke unused grants at the provider. Review
  [agent authentication](agents/agent-authentication.md) and avoid putting
  secrets in shell arguments, browser history or job logs.
- Separate the Proxmox node and guest identities. Compare the printed guest
  fingerprint with the approved public key. Verify each replacement login
  before removing old entries from root **and** user accounts. Refresh
  preserves existing authorized keys. Enroll users created after cloud-init
  separately. See [guest provisioning](reference/machine-types.md).
- Review saved wildcard T3 binds and extra web ports. Select
  `--web-interface-host 127.0.0.1` for the direct backend and
  `--no-default-web-ports` to remove a saved common port set. Keep required
  service ports and specify only the networks that need each one.
  Generic, LAN and service-specific sources add together.
- List preview and forward owners before removing a manager. Retire or
  migrate their routes and review registered Godot publishers.
  [Ordinary HTTPS forwards](services/internal-web-publishing.md#changing-access-to-https-forwards)
  without generic sources become local only. An orphaned route stops the
  change and leaves the previous policy in effect.
- Confirm webhook fingerprints independently. Existing self-signed observations
  now matter on renewal. Configure explicit CA trust before replacing a leaf.
  Keep an independent alert path and check each sender and queue.
  [Notification verification](services/notifications.md)

### Check the live system

1. Verify panel login, T3 pairing and a fresh SSH session from approved
   clients. Confirm an excluded device cannot connect over either address
   family. Test actual RDP and SMB reachability, direct Cloudflare exceptions,
   guest and hypervisor firewalls and any retained Proxmox rules. Repeat
   after reboot. An HTTP panel password can authorize privileged work.
   Confine HTTP to trusted clients and use [verified HTTPS](services/web-panel-setup.md)
   on shared networks. Check local CA fingerprints out of band and remove
   retired roots from clients.
2. Keep the shared Headscale preset for mutually trusted devices. Inspect
   `basaltw headscale-manage access NAME` before enrolling a new trust group.
   Test whether an unrelated builder can reach administrative or publishing
   services through the overlay. Use a custom policy for mixed fleets.
   After restoring a control server, reconcile nodes, approvals and
   revocations made since the backup before reconnecting peers.
3. On dedicated runners verify SSH, firewall and update policy before
   admitting jobs. Separate persistent CI accounts and VMs by trust level.
   Reserve storefront credentials for a publishing host. Restrict allowed
   repositories, authors and workflow changes. Use minimal job permissions,
   project-specific builder enrollment and restricted egress. Test a denied
   project. Refresh Nginx before relying on the
   [deployment checks](services/deployment-safety.md).
4. For delegated tasks review effective provider permissions, sudo paths,
   group membership, worker activity and private receipts. Check that
   restartable service definitions and their inputs are administrator-owned.
   Use short guarded grants or the [thread allowlist](agents/secrets.md#delegating-work-with-fewer-privileges).
   Use separate accounts or VMs when workloads cannot trust one another.
   Pause independent workers when retiring a machine.
5. During revocation [disconnect Guacamole sessions](workstations/guacamole-administration.md)
   and check existing connections have closed. Use a separate trusted device
   for administrator secrets during screen sharing. Check CachyOS firewall
   rules, Windows network profiles, Sunshine pairings and remote desktop
   access. Rotate bootstrap Gogs and HomeBox passwords in the apps and test
   that the old ones fail. Protect retained credentials and the HomeBox
   API-key pepper, including in backups.
6. Test [backup permissions](storage/backups.md#mirrors-and-parity) as an
   unrelated account. Keep an encrypted offline or immutable copy separate
   from mirrors and hard-linked restore points. Rehearse an isolated restore
   and reapply access removals before reconnecting. Check
   [Syncthing discovery and relays](storage/syncthing.md) after refresh.
7. Verify Fail2ban enforcement, AppArmor activation, audit collection and
   log retention after reboot. Monitor missed runs, queue growth, failed
   updates and pending reboots independently of the normal alert channel.
   Send an authorized test event and confirm a failed delivery is visible.

The [security qualification plan](plans/security-configuration.md#verification-and-release-qualification)
lists remaining platform checks.

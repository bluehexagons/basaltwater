# Managed Syncthing

The Syncthing integration provides private, bidirectional file exchange for a
known group without requiring a VPN or a publicly reachable server. Syncthing
encrypts device-to-device traffic and can use outbound relays when direct
connections are unavailable.

Basaltwater owns the service boundary: a non-root systemd service, an
authenticated HTTPS admin endpoint, one configurable writable storage root,
and conservative network defaults. The Syncthing web GUI owns devices,
folders, folder direction, and versioning. Rerunning Basaltwater preserves
those GUI changes.

For LAN use, turn off global discovery and relaying in Syncthing's connection
settings. Keep local discovery only on trusted networks, or enter direct device
addresses. Refresh preserves all three choices and keeps NAT traversal off.
Verify a sync with the intended peers after refresh. To enforce LAN-only
traffic, also restrict the service's network access at the firewall. Connections
to public discovery or relay servers can disclose device and address metadata.

## Install the endpoint

Save the web administrator password in the workspace credential store, then
enable Syncthing:

```bash
basaltw credentials set syncthing-admin --service syncthing --destination fileserver
basaltw setup server_lite fileserver admin --syncthing
```

The credential command prompts without exposing the password in shell history.
The final `Access:` summary includes the server device ID and HTTPS admin URL.
The same details are repeated after a successful `patch`. The default login
username is `syncthing-admin`; choose a different workspace credential name
with `--syncthing-admin USERNAME`:

```bash
basaltw credentials set file-admin --service syncthing --destination fileserver
basaltw setup server_lite fileserver admin \
  --syncthing --syncthing-admin file-admin
```

The HTTPS listener uses the existing Basaltwater web gateway, certificate, and
access-source policy. If the server uses its local CA, enroll that public CA on
each administrator's browser device as described in
[Internal HTTPS sites and previews](../services/internal-web.md#certificate-trust). Do not
disable certificate verification.

## Choose the storage root

The default storage root is `/srv/syncthing`. Select another bounded service
path with `--syncthing-root`; `/data` and paths below `/data`, `/mnt`, `/srv`,
or `/var/lib` are accepted, except reserved system trees (including their
empty or nonexistent descendants), such as `/var/lib/dpkg`, `/var/lib/apt`,
and `/var/lib/systemd`, and the managed Syncthing state directory:

```bash
basaltw setup server_lite fileserver admin \
  --syncthing --syncthing-root /mnt/team-files
```

Basaltwater creates a missing root below an existing parent, or prepares an
empty root for the setup user with mode `0770`. Choose a dedicated filesystem
or directory without nested mounts or aliases of the private service state.
Setup verifies any Basaltwater-declared VM data mount
before writing to it, and the generated service also uses `RequiresMountsFor=`
for declared or separately managed mounts. This prevents a missing disk from
redirecting setup or synchronization writes into the root filesystem.

Setup refuses to adopt a nonempty directory unless it is already explicitly
prepared: owned by the setup user and their primary group, with owner read,
write and traversal permissions and no access for other users. Such roots
retain their existing mode, group permissions and ACLs on reruns, including
re-enabling a removed service. A verified declared mount can be initialized
with only its provisioning marker and an empty `lost+found`; a mount declaration
does not authorize adopting other existing data.

For a deliberately selected existing data directory, review its contents and
confirm it contains only Syncthing data before preparing the directory itself
on the server. For example, with setup user and primary group both `admin`:

```bash
sudo chown admin:admin /mnt/team-files
sudo chmod 0770 /mnt/team-files
```

Do not apply these commands recursively or to another service's live state.
Existing files may need a separate, deliberate permissions migration. Setup
never changes ancestor ownership, permissions or ACLs. Before stopping or
replacing the service, it checks root read, traversal and write access as the
actual service user. If a private ancestor blocks access, explicitly grant
that user traversal on the selected ancestor (for example with a targeted
`setfacl -m u:admin:--x /mnt/private`), or choose an accessible root, then rerun.

### Provision a VM with dedicated Syncthing storage

When provisioning a Proxmox VM, declare the root disk, a named data disk, its
guest mount, and the matching Syncthing root together:

```bash
basaltw credentials set syncthing-admin --service syncthing --destination 192.168.0.60

basaltw setup server_lite 192.168.0.60 admin \
  --provision-on pve1 --name fileserver \
  --cores 2 --memory 4G \
  --storage root local-lvm 32G \
  --storage syncthing-data bulk-lvm 512G \
  --storage-mount syncthing-data /srv/syncthing ext4 empty \
  --disk-backup syncthing-data \
  --syncthing --syncthing-root /srv/syncthing
```

Replace the Proxmox host, pools, target address, and sizes with the deployment's
values. The named disk and `--storage-mount` are provisioning declarations;
`--syncthing-root` tells the service which mounted tree it may use. Keeping the
same path for both makes the dependency explicit and fail-closed. Proxmox disk
backup inclusion does not replace Syncthing versioning or an independent
off-host backup.

For an existing Basaltwater-managed QEMU VM, start with the command shown by
`basaltw cmd fileserver` so its other service choices remain intact, then
append the new disk, mount, and Syncthing flags. Existing storage declarations
may be left in that reconstructed command unchanged, or the shorter storage
portion may contain only the addition:

```bash
basaltw credentials set syncthing-admin --service syncthing --destination 192.168.0.60

basaltw setup server_lite 192.168.0.60 admin \
  --provision-on pve1 \
  --storage syncthing-data bulk-lvm 512G \
  --storage-mount syncthing-data /srv/syncthing ext4 empty \
  --disk-backup syncthing-data \
  --syncthing --syncthing-root /srv/syncthing
```

Basaltwater merges the saved root disk and existing mounted disks, verifies
them at Proxmox, checks capacity, and hot-adds only the newly named blank disk.
The same additive workflow supports ordinary mounted data disks unrelated to
Syncthing. It does not replace a missing old disk, adopt a manually attached
volume, or resize or detach storage.

To change `--syncthing-root` while preserving folder IDs, stop the managed
service, keep a private backup of `config.xml`, move the data, and update the
folder paths in the offline configuration. Then rerun setup with the new root.
The running GUI accepts paths only within the currently active root. Setup
checks an existing endpoint against the requested root before activation.
Choose paths whose components are real directories.

## Add people and folders

1. Open the **Syncthing admin** URL from the final access summary and sign in.
2. Have each coworker install Syncthing and send you their device ID.
3. In the server GUI, select **Add Remote Device**, enter the ID and a helpful
   name, and save it. Do not mark a coworker as an introducer.
4. Select **Add Folder**, choose a distinct path below the configured
   Syncthing root, and select only the devices that should receive it. Folder
   roots cannot overlap because a peer with access to a parent folder would
   also control the nested folder's path.
5. On each coworker's client, add the **Syncthing device ID** from the final
   access summary and accept the offered folder at an appropriate local path.

Coworkers need only the Syncthing client. They do not need the admin URL, its
password, SSH access, a VPN, or access to one another's devices. A normal
**Send & Receive** folder is bidirectional. Use separate folders for groups
that need different access, because Syncthing does not provide per-file ACLs
inside one folder.

New folders default to the configured storage root and staggered versioning for
up to one year. Both are visible and adjustable in the GUI. Existing folder
settings are retained on a successful Basaltwater rerun. Use built-in
versioning with storage inside each folder and the default `.stfolder`
marker. Keep automatic folder acceptance disabled. Versioning is useful recovery
but is not an independent backup; retain server snapshots or another backup
for disk loss, administrator mistakes, or compromise.

Versioning archives changes received from another device; it cannot preserve
the previous contents of a file edited locally on that same endpoint. Staggered
history keeps the oldest version in each retention interval, starting with
30-second intervals during the first hour and widening as versions age. A
one-year maximum age does not guarantee every intermediate edit survives.
Restore an archived copy on the device holding that history; the restored file
then synchronizes to its peers. See Syncthing's
[versioning rules](https://docs.syncthing.net/users/versioning.html).

Concurrent edits can produce a `sync-conflict` copy that also synchronizes to
peers. Review both copies and resolve the contents deliberately; Syncthing does
not merge their text. See its
[conflict behavior](https://docs.syncthing.net/users/syncing.html#conflicting-changes).

## Administrator credential rotation

Replace the stored credential and reconcile the saved setup:

```bash
basaltw credentials set syncthing-admin --service syncthing --destination fileserver
basaltw patch fileserver --syncthing
```

Use the custom username instead when `--syncthing-admin` was selected. Setup
resets the web login from that workspace credential but preserves the server's
device identity, remote devices, folders, and their settings. For a routine
membership or folder change, use the GUI only; no setup rerun is needed.

## Service operations and removal

```bash
sudo systemctl status basaltwater-syncthing.service
sudo journalctl -u basaltwater-syncthing.service -n 200 --no-pager
```

The device certificate and database live in
`/var/lib/basaltwater/syncthing`. Preserve that directory to retain the server
device ID. The Debian package remains authoritative, and Syncthing's
self-updater is disabled.

Reruns reject symlinked state directories, identity files, and service paths
before changing ownership or generating configuration. Setup verifies that
the managed daemon stopped before updating its offline configuration; a failed
stop aborts instead of racing the running service.
Runtime staging makes `/var/lib/basaltwater` private to root. Syncthing setup
reapplies a traverse-only ACL for the service user on that parent before
checking the existing endpoint, then verifies access as that user. Its own
state directory remains mode `0700`; device keys and configuration are retained.

Reconciliation snapshots the managed unit and its activation/enablement state,
then stops the daemon and privately snapshots the latest `config.xml` before
changing the login. Generation, unit publication/verification, activation, and
API policy/health checks share this recovery boundary. A failed replacement
restores the prior XML bytes, owner, group and mode, the prior unit, and its
activation/enablement state; a previously active endpoint must also regain API
health. The certificate, device key, database and synchronized files stay in
place and are never rolled back. Incomplete certificate/key pairs are refused
instead of silently generating a different device identity.

A failed first install remains stopped and disabled, with generated identity
and configuration retained for a later attempt. If rollback cannot be verified,
setup reports failure and retains a private
`/var/lib/basaltwater/.syncthing-recovery-*` directory and
`/var/lib/basaltwater/.syncthing-operation.json` marker. The snapshots contain
login configuration and must remain private. An unfinished marker blocks another
reconciliation. Inspect the recorded unit state and snapshots using the
[transaction recovery guidance](../operations/transaction-recovery.md); verify
the restored login, device identity, unit and activation state before resolving
the marker. Do not delete recovery evidence merely to retry setup.

When upgrading an existing endpoint, use the legacy GUI or a stopped-service
configuration edit to correct out-of-root or overlapping folder paths, turn
off automatic folder acceptance, and move any custom version archive into the
normal per-folder layout before rerunning. Setup refuses unsupported folder
settings and preserves the previous configuration and activation on failure.

On a combined Samba/Gogs/Syncthing server, use separate sibling roots, such as
`/srv/shares`, `/srv/gogs`, and `/srv/syncthing`. Do not synchronize or export
live Gogs state. Sharing the same writable files through Samba and Syncthing
also requires deliberate Unix group/ACL design; the default per-share Samba
groups and Syncthing service account do not automatically grant each other
access. Separate roots avoid setup changing the other service's ownership.

To remove the service and HTTPS route while preserving state and files:

```bash
basaltw patch fileserver --no-syncthing
```

Saved settings from older versions may name a reserved system tree such as
`/var/lib/dpkg`. They remain readable so this removal command can run, or so
`basaltw patch fileserver --syncthing-root /srv/syncthing` can select a safe
replacement. An unchanged reserved root cannot be activated or re-enabled;
removal preserves it only as saved metadata and does not prepare or modify it.
Malformed paths and other invalid saved settings still require correction.

Removal requires a successful disable operation and confirmed terminal stopped
and disabled states. Bus errors, transitional states and uncertain enablement
preserve the unit for diagnosis; check `systemctl status` and `systemctl
is-enabled` and retry after resolving the failure.

Re-enabling the endpoint retains the configured storage root, device ID, and
GUI-managed sharing state. Delete `/var/lib/basaltwater/syncthing` or the
configured storage root only as a separate, deliberate cleanup after verifying
the data is no longer needed.

## Security boundaries

- The managed GUI and API remain available over loopback HTTP at
  `127.0.0.1:8384` and through the existing HTTPS gateway. The native Syncthing
  listener lives on a private Unix socket. The managed endpoint validates
  every configuration write before forwarding it, and the service validates
  its stored configuration before starting Syncthing. API clients change
  sharing using a complete configuration via `PUT /rest/config`.
- Folder roots and their version storage must stay within the configured
  storage root. The service checks for symlink traversal, nested mount points,
  and bind aliases of the application state. Its private mount view keeps
  later host mount changes out of the service. Stop the service before
  changing mounts under its storage root.
- The service runs as the setup user. That Unix identity and administrators
  with root access can access the application state and private socket. Treat
  accounts with write access to folder path ancestors as trusted storage
  administrators.
- `PrivateTmp=true` and `PrivateDevices=true` retain private namespaces.
  `/tmp`, `/var/tmp`, and `/dev/shm` are explicitly read-only, closing temporary
  filesystem exceptions to `ProtectSystem=strict`. The unit provides no
  writable general temporary directory: any temporary-file requirement must
  use the approved storage root or private service state, rather than widening
  the sandbox.
- Setup disables automatic router mapping in the stored configuration before
  starting Syncthing. The managed GUI and API keep this setting disabled.
  Existing routing can permit direct device connections, and outbound relay
  fallback remains enabled.
- Device IDs grant folder-level Syncthing trust, not Unix or general network
  access. A compromised authorized device can still replace or delete shared
  data.
- Do not synchronize live databases, virtual-machine images, or application
  state that requires transactional consistency.
- A second Syncthing instance using TCP/QUIC 22000 or GUI port 8384 conflicts
  with the managed service.
- This capability is rejected for `server_proxmox`, the root account, and OCI
  targets. Use a normal Debian VM, LXC, workstation, or physical server.

# Git and SMB enrollment across controllers

Planned for managed Debian storage and agent VMs. Use the current
[Git access](../agents/git-access.md) and [Samba](../storage/samba-shares.md)
guides for manual setup. The proposed repeatable setup/patch flags are:

```text
--gogs-enroll SERVER [USER]
--smb-enroll SERVER SHARE MOUNTPOINT [USER]
```

One server setup and one client setup should suffice when verified root SSH
access and a registered infrastructure provider are available. Select either
service independently, including separate servers and data disks. Gogs
enrollment suppresses implicit GitHub credential import across save, patch,
refresh and reconstruction. Preserve explicit GitHub selection and existing
target GitHub credentials. SMB enrollment alone leaves Git defaults intact.

## Ownership and access

- **Server:** own stable service identities, endpoints, user/grant records,
  recoverable generated service credentials and generations. Use supported
  native service administration. A share with omitted users denies access
  initially; enrollments contribute to direct membership without replacing it.
  Resolve logical share to exactly one export and preserve its access mode.
- **Client:** own stable target/local-user identity, installed credentials and
  trust, saved intent and observed generation. Generate an account name from
  the initial client name and stable suffix, preserving it after rename.
  Explicit account adoption is separate. Initially allow one Git identity per
  user and HTTPS origin. Trust the server's verified certificate for that
  origin, install LFS before clone, and use native systemd SMB automounts.
- **Controller:** resolve saved server names and coordinate via verified SSH.
  A second controller imports discovery metadata or uses an explicit address,
  checks the stable server ID and requires its own SSH authority. Keep only
  non-secret observations on controllers. Relay the selected credential through
  private stdin or protected staging, with no values in logs, argv, saved
  state or artifacts. Preserve required storage mounts and keep live service
  data and active worktrees on their respective local filesystems.

## Delivery and acceptance

1. Prove secret-safe Gogs account administration and Samba session revocation
   against supported releases. Decide repository creation versus namespace-only
   enrollment, password/token mechanics, inventory bootstrap, share precedence,
   explicit adoption and removal before finalizing the schema.
2. Add validated optional usernames, name resolution, duplicate and conflict
   handling, safe state round trips and explicit target lock ordering. Dry
   runs generate no IDs, grants or secrets. Saves without enrollment retain
   their behavior. Own durable operation IDs/phases and generation checks on
   both targets before mutating users or grants.
3. Qualify Git-only, SMB-only and combined enrollments through real setup,
   refresh and reboot. Use a fresh Git/LFS clone and an allowed push to prove
   repository permissions. Exercise deny-all empty shares, read-only and
   read/write grants, two clients and failed required mounts. All Samba
   reconciliation callers preserve independent enrollment grants.
4. Qualify retry, detach, revocation, rotation and recovery from a second
   controller with an empty credential store. Drop SSH before and after
   account, grant and publication effects. Retain uncertain state and inspect
   before replay. Detached clients, revoked grants and deleted accounts are
   separate lifecycle actions. Preserve data/other consumers, handle active
   SMB sessions and distinguish a cloned client from a restored old generation.

Provider login and desktop pairing stay separate from storage enrollment.
Publish operator commands and exact supported recovery once verified. Record
remaining platform and restore cases in the [coverage map](testing-coverage.md).

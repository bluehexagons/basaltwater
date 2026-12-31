# Password management, sync and optional sharing

Proposed. Start with a personal vault on a trusted workstation. Let the owner
use it offline, sync it to a second device and fill a login in a browser without
ever granting access to another person, a managed machine or an agent.

**Recommendation.** Start with KeePassXC on the desktop and keep the
controller independent of the owner's password manager. The
[manager comparison](password-manager-options.md) covers terminal and hosted
alternatives and the two-broker trial. No provider is required or enabled.

**Next step.** Test an owner-initiated transfer over verified SSH to two
disposable VMs. Refuse an existing name on first delivery. For an update,
check the destination ID and revision that the owner reviewed. Confirm a
local edit stops the update and leaves both copies recoverable.

## What stays private

Today's [Secrets page](../agents/secrets.md) already generates passwords,
shows one-time codes, imports logins and restores earlier values. Its
[broker](secret-store.md) stores unencrypted files readable by root. Even a
`private` entry is visible to the panel owner. Copying that directory to more
machines would give every administrator the whole collection.

Keep the personal vault encrypted on the owner's devices and unlock it
independently of any panel login. Keep it off agent-controlled desktops.
Existing installations keep their local stores and policies. Leave sync,
sharing and browser integration off by default, including after upgrades and
imports. Local use needs no new network listener.
[Workspace credentials](../agents/credentials.md) and [runtime bindings](../services/runtime-bindings.md)
retain their own lifecycles.

| Owner's choice | What changes |
| --- | --- |
| Keep a vault local | Search, edit, generate, copy and fill on this device. No server or recipient required. |
| Sync my devices | Enroll another trusted device for the selected vault. Either device can edit it while online. Other vaults stay local. |
| Send to a machine | Copy selected fields of one revision to a verified broker. Future updates require a separate choice for each destination. |
| Share with a person | Invite a verified recipient to read selected fields of one item. No panel login, edit rights or access to later revisions. |
| Allow an agent | Review access on the receiving machine under its [existing grant rules](../agents/secrets.md#approve-access). Grants never travel with a password. |

## Everyday use and recovery

- Store multiple accounts per site, exact sign-in origins, passwords, tokens,
  secure notes and recovery codes. Offer a password and passphrase generator,
  local reuse checks, searchable labels, history and undo. Make time-based
  one-time passwords (TOTP) optional. Storing both factors together means
  someone who unlocks the vault can use both.
- Lock on inactivity, screen lock or explicit request. Hide values by default.
  Clear a copied value after a short delay only if the clipboard still holds it.
  Clipboard history and a compromised unlocked device can retain copies.
- Preview selected logins from an owner-authorized broker or password manager.
  Flag duplicates and omitted fields before writing. Keep the source intact.
  [Broker CSV](../../lib/secret_formats.py) is plaintext and omits TOTP seeds.
  Use it only for deliberate interchange. Never use exports as a sync protocol.
- Support an encrypted, versioned backup and test restore on a clean device
  with recovery material kept separately. Restore into a local vault without
  restoring device enrollments, recipients or broker links. Explain what
  becomes unrecoverable if all unlock and recovery material is lost.

## Sync between owner devices

Require end-to-end encryption and a self-hosted option for sync. Evaluate the
[file and service options](password-manager-options.md#sync-and-sharing).
Require confirmation from a trusted device or explicit recovery to
enroll another. Show enrolled devices, last successful sync and pending changes.
Protect values, titles, URLs and usernames from the relay. Document what it
can still observe, including traffic timing and sizes.

Use stable item IDs across renames and require the expected revision on write.
Start with read-only offline access to the last synced copy. Mark stale data.
On concurrent edits or an edit racing deletion, preserve both versions for
owner review. Retain deletion records so reconnecting devices cannot silently
revive old passwords. Reject replayed updates and retry interrupted writes
without creating duplicates. Removing a device must exclude it from future
updates, including by replacing affected encryption keys where needed.

## Optional delivery and sharing

### Managed machines

An owner could import a registry login from `build.example` into the vault,
send a copy to `test.example` and choose which hosts receive later updates.
Before each new link, show the verified host, fields, access level and expiry.
Root, the panel owner and anyone with readable host backups can see the copy.

1. Extend the [owner controller](../../lib/secret_control.py) over verified
   root SSH. Add a [broker operation](../../common/service_tools/privilege_secrets.py)
   to read only reviewed fields at the expected revision. Today's `reveal`
   returns all secret fields. Transfer only logins and tokens through private
   pipes. Exclude notes, history, TOTP seeds, recovery codes and SSH keys.
2. Create a `private` entry outside `agent/` and groups. Stop on name collisions.
   Require a local decision to expose it to agents. Preserve requester checks
   and strict limits. Never copy approvals or broaden a grant.
3. Send updates one way from the unlocked vault. Track the item, verified
   destination, broker entry ID and last confirmed revisions. Update only
   linked fields. Pause on an open entry, changed host identity, local edit
   or policy change. Reconcile a lost acknowledgement before retrying.
4. Show each destination as current, pending or in conflict. Let the owner
   stop updates to one host. Deleting the source stops all its updates and
   prompts for separate cleanup on each host.

### People and revocation

Require the named recipient to accept an expiring invitation. Encrypt only the
reviewed fields for that recipient. Check permission and expiry online before
release. Record who shared, received or revoked which revision and when in a
private activity log. Keep values out of logs and notifications.

Let the owner revoke one share or turn sharing off while keeping device sync.
Cancel affected deliveries, offer to archive broker copies and end grants
separately, and report unreachable hosts.
Revocation cannot erase a saved password or an offline copy. To end its use,
[rotate or revoke it at the issuing service](https://cheatsheetseries.owasp.org/cheatsheets/Secrets_Management_Cheat_Sheet.html#27-secret-lifecycle).

## Browser integration

Test [KeePassXC-Browser](https://keepassxc.org/docs/KeePassXC_UserGuide)
on the owner's workstation first. Keep browser pairing independent of broker
delivery. Check which [permissions the packaged extensions request](password-manager-options.md#browser-checks)
before offering installation. Let the manager handle unlock and fill.
Basaltwater would handle destination review, transfer and status. Keep transfers
manual unless the manager can authorize access to only the selected item.
Consider a native vault only after identifying unmet needs and reviewing key
management, recovery and maintenance costs.

If a dedicated extension is needed, start with click-to-fill on Chromium and
Firefox. Use [temporary tab access](https://developer.chrome.com/docs/extensions/develop/concepts/activeTab)
and a separately installed, unprivileged native messaging host. Allow only the
published extension IDs in the [Chromium](https://developer.chrome.com/docs/extensions/develop/concepts/native-messaging)
and [Firefox](https://developer.mozilla.org/en-US/docs/Mozilla/Add-ons/WebExtensions/Native_messaging)
manifests. Pair each profile locally. Keep unlock keys in the desktop client.
Give the extension no root SSH, panel credentials or direct access to
[Secrets pages](../agents/privilege-broker-policy.md#trust-boundaries).

1. On a click or shortcut, get the top-level HTTPS origin from the browser.
   Show matching accounts in trusted UI using exact scheme, host and port.
2. Before filling, recheck the selected tab, document, origin and vault lock.
   Refuse frames, hidden fields and cross-origin form actions. Release only
   the selected login. Assume [the page can read filled fields](https://developer.chrome.com/docs/extensions/develop/security-privacy/stay-secure#content_scripts)
   even without submission.
3. Never auto-submit or cache values in extension storage. Add explicit
   generate, save and update prompts later. Treat mobile autofill and passkey
   storage as separate projects.

## Delivery and acceptance

1. **Local use and transfer.** Repeat the two-broker trial on disposable VMs
   with synthetic data. Verify lock, backup restore, disabled sharing, private
   visibility and unchanged grants on unrelated items. Check logs, arguments,
   diagnostics and saved plans for leaked values.
2. **Owner sync and browser use.** Test device loss, offline reads, simultaneous
   edits, deletion, interrupted sync and stale restore. On Chromium and Firefox
   verify correct account selection and refusal on lookalike sites, navigation
   during selection and lock. Record which versions and settings pass.
3. **Optional sharing.** Require security review of recipient identity, key
   handling and revocation before enabling it. Test expiry, removal, rotation,
   a locally changed broker and a disconnected target. Confirm the old grant
   cannot read the new revision and unrelated devices still sync.

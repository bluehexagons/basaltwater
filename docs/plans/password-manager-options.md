# Password manager comparison

For the [password management plan](password-management.md), start with
**KeePassXC on the owner's desktop** and accept one selected password through
the existing controller. Keep `pass` available to terminal users. Neither
requires a new server, a Basaltwater extension or a change to agent access.
No candidate has qualified for unattended delivery or shared access.

## What fits Basaltwater

The [Python 3.11+ package](../../pyproject.toml) has no required third-party
modules. The [panel](../agents/contributing/web-panel.md) renders forms on the
server and isolates Secrets in the approval service. Prefer a manager the owner
can install, update and remove independently. Keep the master password, vault
file, unlock session and browser profile outside Basaltwater. Leave managed
hosts with their existing broker.

| Candidate | What the owner runs | Main trade-off |
| --- | --- | --- |
| [KeePassXC](https://keepassxc.org/docs/KeePassXC_UserGuide) | Qt desktop, encrypted KDBX file and optional browser extension | Offline editing and a structured login form. The [CLI](https://manpages.debian.org/trixie/keepassxc-full/keepassxc-cli.1.en.html) can return one field but unlocks a database. |
| [pass](https://www.passwordstore.org/) | Shell script and GnuPG, optionally Git and [Browserpass](https://packages.debian.org/trixie/webext-browserpass) | Smallest addition where GnuPG is installed. Filenames reveal entry names and the first-line password convention is optional. |
| [gopass](https://github.com/gopasspw/gopass) | CLI with separate stores, recipient lists and Git sync | Password-only output and team stores are useful. [Browser integration](https://github.com/gopasspw/gopassbridge) adds a native helper and extension. |
| [Bitwarden Lite](https://bitwarden.com/help/install-and-deploy-lite/) | Official Docker deployment with a SQLite option, plus [clients](https://bitwarden.com/help/getting-started-browserext/) | First hosted option to test for built-in device sync. Requires an installation ID, server maintenance and backups. |
| [Vaultwarden](https://github.com/dani-garcia/vaultwarden) | Independent Rust service with Bitwarden clients and [SQLite by default](https://github.com/dani-garcia/vaultwarden/wiki/Backing-up-your-vault) | Compact self-hosted alternative. Qualify client compatibility across upgrades and restore attachments alongside the database. |
| [Psono](https://doc.psono.com/admin/development/server.html) | Python and Django server with [PostgreSQL](https://doc.psono.com/admin/installation/install-postgres-db.html) | [API keys](https://doc.psono.com/user/api-key/overview.html) can restrict reads to assigned secrets with local decryption. Worth testing if delegated access justifies a separate application and database. |

The Debian 13 amd64 packages for KeePassXC Full and its extension total
38.8 MiB installed, compared with 5.9 MiB for pass and Browserpass. These
figures sum the packages' declared sizes, excluding dependencies such as Qt,
GnuPG and the browsers. Neither pair belongs on the receiving VMs.

Embedding [PyKeePass](https://packages.debian.org/trixie/python3-pykeepass)
would put database access in the controller and add dependencies for parsing,
cryptography and one-time codes. Keep that work in the owner's manager.

## What the local trial established

On Debian 13, a test harness used KeePassXC 2.7.10 and pass 1.7.4 with
disposable stores. For each manager it sent one synthetic password through
the [controller's standard input path](../../lib/secret_control.py) to two
independent [broker fixtures](../../tests/test_privilege_secrets.py) at
`private`, then updated only the first. The first held revision 2 and the
second retained revision 1. Both preserved Unicode and surrounding spaces,
excluded a test note, hid the entry from agent searches and refused agent
reads. Neither use log contained the test values. The trial used local
dispatch with simulated identities. It did not exercise SSH, installed
services or browser fill.

- KeePassXC's `show -a Password` returned only the password. A title can match
  multiple entries. Have the owner confirm the account and full group path.
- `pass show` returned the entire record. The harness selected the first line
  from a known format. Reject ambiguous records before sending anything.
- Keep selection and unlock on the owner side. A process that can return one
  field may still have authority to read others. Even the
  [Bitwarden CLI](https://bitwarden.com/help/cli/) uses a vault session for
  password lookup. Never give a broker that session.

The current `secrets set` updates an existing name after looking up its latest
revision. Use a create-only operation for first delivery and require the
previously reviewed revision on subsequent writes. A successful pipe alone
does not establish which source revision the owner approved.

## Sync and sharing

- **File sync.** [Managed Syncthing](../storage/syncthing.md) could carry a
  dedicated KDBX file between trusted owner devices. Keep unlock material
  outside the folder. [Conflicts](https://docs.syncthing.net/users/syncing.html)
  produce file copies. In a local trial with two diverging databases,
  KeePassXC's merge preview left both intact and applying the merge selected
  the newer edit. Pause delivery until the owner resolves conflicts. File
  replication alone cannot enforce item revisions or revoke downloaded copies.
- **Service sync.** [Bitwarden sync](https://bitwarden.com/help/vault-sync/)
  and [read-only offline access](https://bitwarden.com/help/using-bitwarden-offline/)
  fit the device workflow. Test concurrent edits, stale restores and device
  removal before relying on those guarantees.
- **Other people.** KeePassXC's [KeeShare](https://keepassxc.org/docs/KeePassXC_UserGuide)
  shares groups. [Bitwarden sharing](https://bitwarden.com/help/sharing/)
  distinguishes ongoing shared access from temporary copies. Neither implies
  approval for a named recipient to read only specified fields of a particular
  revision. Keep that feature off until those limits can be enforced.

## Browser checks

On Debian 13, [keepassxc-full](https://packages.debian.org/trixie/keepassxc-full)
includes browser support. [keepassxc-minimal](https://packages.debian.org/trixie/keepassxc-minimal)
omits it. Both [KeePassXC-Browser](https://packages.debian.org/trixie/webext-keepassxc-browser)
1.9.7 and Browserpass 3.7.2 requested broad site access in the inspected
Debian packages. Debian's Browserpass shipped a Manifest V2 build for Chromium, which
[Chrome 139 and later cannot run](https://developer.chrome.com/docs/extensions/develop/migrate/mv2-deprecation-timeline).
Upstream [Browserpass 3.10.0](https://github.com/browserpass/browserpass-extension/releases/tag/3.10.0)
introduced Manifest V3. Test maintained builds with their matching native
helpers in fresh Chromium and Firefox profiles for explicit fill,
exact origin matching, lock and disconnect. Leave installation optional.

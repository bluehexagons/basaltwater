# Native Headscale hosting foundations

The target-side implementation is `web.headscale_steps.configure_headscale`,
wired through the native-network plugin with root administration and recovery
commands. See the
[project plan](../plans/headscale.md), [network contract](../plans/headscale-networking.md) and
[qualification record](../testing/headscale.md). Offline tests alone do not
qualify deployment or client platforms.

## Installation contract

The step requires Debian, root, APT, persistent systemd services, active Nginx,
Certbot and an active project-managed UFW firewall. The parent setup plan must
provision those prerequisites first. Fresh setup installs the official
[Headscale 0.29.9 release](https://github.com/juanfont/headscale/releases/tag/v0.29.9)
on amd64 or arm64 after verifying SHA-256 and DEB metadata. The release
includes Go 1.27.5 security fixes and retains the Tailscale 1.80.0 client
minimum. The [reviewed package digests](../../lib/headscale/server.py) cover
0.29.7 through 0.29.9 for setup reconciliation and administration.

The [tagged config example](https://github.com/juanfont/headscale/blob/v0.29.9/config-example.yaml)
is the configuration reference; the package supplies its native service account
and hardened systemd unit. A fresh setup downloads the package and obtains the
control certificate first, so correct a DNS or router mistake and rerun the same
command. Installation then persistently masks the service before
APT runs and holds the package against unattended upgrades. The mask remains
after failed or interrupted installation, including across reboot. Activation
unmasks only after configuration validation. A caught fresh-setup failure masks
the service again before stopping it, including failure to publish ownership
metadata after successful native activation. Reconcile the retained operation
and installation before explicitly unmasking it during recovery.

The capability is independent of client enrollment. `headscale=None` performs no
work. `True` validates complete configuration and preflights declared and actual
conflicts before installation. `False` stops and disables a managed service,
retaining its endpoint binding, data, keys, configuration, policy and Nginx site.
Dry runs validate supplied settings without package, filesystem or service writes.

Provide a direct public control hostname such as `vpn.example.com`, a distinct
MagicDNS suffix such as `mesh.example.net`. Relay IPv4 and IPv6 addresses are
optional. Without them clients reach the relay through the control hostname, which
suits a changing address. Supplied addresses must be reachable by the intended clients.
Public DNS, NAT and external firewalls must deliver
TCP 80/443 and UDP 3478 to this server. Address syntax cannot prove reachability;
that requires disposable-system qualification. Nginx listens on both families;
dual-stack STUN behavior also needs platform qualification. The control host
cannot join its own network. Candidate `headscale_resolvers` remain unverified
controller metadata and are never advertised.

The generated native config is JSON (valid YAML), with SQLite, loopback control
8080, metrics 9090 and gRPC 50443. The native management socket has mode 0600:
root and the isolated `headscale` service account can access it; ordinary users
and portal processes cannot. Config and policy are root-owned, readable by the
service group; data and keys are private to the service account. The manifest
and operation state under `/var/lib/basaltwater/headscale` are root-only.

Embedded DERP verifies clients, advertises any supplied relay addresses and uses
direct STUN UDP 3478. The relay map uses only the embedded relay. Logtail is
disabled, and fresh configurations use Headscale's default release checks and
client update settings. Fresh networks receive an
explicit all-to-all ACL policy: approving enrollment grants access to the shared
network subject to service authentication. [Access modes](headscale-management.md#people-devices-and-access)
narrow it. Tailscale accepts this traffic ahead of UFW on Linux. MagicDNS starts
with no global resolver override. Verified DNS adoption belongs to a later step.

Nginx terminates trusted TLS using existing Certbot webroot and renewal patterns,
forwards native control/WebSocket upgrades and replaces forwarding headers with
observed values. Access and error logging for this virtual host are disabled to
avoid recording visitors. The one exception is an opened sign-in page, whose Auth
ID goes to the system journal so that
[`approve`](headscale-management.md#people-devices-and-access) can match a short
code. Headscale forgets an Auth ID after 15 minutes, and using one needs root on
this server. A rerun adds this to an unedited site from an earlier version and
keeps an edited one. Existing usable certificates are reused. There is no browser login gate, SSO, route advertisement, exit node or
Cloudflare route for the control endpoint. Unrelated Cloudflare services remain
supported. Existing conventional Cloudflare YAML ingress files and effective
Nginx hostname bindings are checked; external/provider-managed routes require
operator reconciliation during qualification.
Listener checks inspect the local endpoint's final port and transport, preserving
valid IPv6 addresses whose components happen to match reserved port numbers.

## Managed public DNS

`--headscale-dns` lets the control server keep its own IPv4 address records in
Cloudflare, which suits a changing home address. It uses the [token saved on the
controller](../agents/credentials.md#cloudflare-dns-token) for the closest parent
zone. The first setup asks for one in a terminal when none is saved, and stops before
any change otherwise. `--headscale-dns-token-file PATH` uses a mode-600 file for one
run instead, for example in automation.

Before provisioning, the controller confirms that the token can read the zone and
that no CNAME or second address blocks the control and onboarding names. Setup then
creates or updates one DNS-only `A` record per name. It adopts an existing record
that already holds the current address and refuses one that points elsewhere, since
Basaltwater did not create it. IPv6 (`AAAA`) records are reported and never changed.

`basaltwater-headscale-dns.timer` looks up the public IPv4 address through
Cloudflare's `1.1.1.1` every five minutes and reviews the records hourly or after a
change. The service runs as a temporary unprivileged user. New certificates use the
same token for DNS validation, so TCP 80 does not need forwarding. Setup reissues a
certificate that would still renew the other way.

The token stays in `/var/lib/basaltwater/headscale/cloudflare.ini`, readable by
root. It can change every record in the zone, and backups exclude it. Each setup or
patch sends the token saved on the controller, so a rebuilt server gets it too.
Without a saved one, the server keeps its copy. `--no-headscale-dns` stops the timer, returns the
certificates to HTTP validation and then deletes the token, leaving the records.
Forward TCP 80 first. If the switch fails, the token stays so renewal keeps working.

```bash
systemctl status basaltwater-headscale-dns.timer
journalctl -u basaltwater-headscale-dns.service
```

## Public certificates for machines

`--headscale-certificates` gives enrolled machines publicly trusted certificates for
their MagicDNS names, so devices have no certificate authority to install. It
enables managed public DNS and is saved. Let's Encrypt publishes every certificate,
so the names become public. The names do not resolve outside the network.

```bash
basaltw patch 192.0.2.10 agent --headscale-certificates
basaltw patch 192.0.2.21 agent    # each machine with a panel or web interface
```

Each machine creates its own key, which never leaves it. The controller passes the
machine's certificate request to the control server, which accepts exactly the name
under which it knows that tagged machine. The DNS token stays on the control server.
Personal devices get no certificate.

The control server renews every day what has a third of its lifetime left, and
publishes the result at `https://vpn.example.com/basaltwater/certificates/`. Machines
collect it daily. Renewal needs neither the controller nor a new request. A machine
removed from the network loses its registration at the next renewal.

The panel, shared site and forwards serve this certificate for the MagicDNS name.
LAN addresses keep the machine's own certificate authority. If a certificate cannot
be issued, setup says why and continues with the private one.

`--no-headscale-certificates` deletes the published certificates and requests. A
machine returns to its private certificate at its next patch.

```bash
journalctl -u basaltwater-headscale-certificates.service    # control server
journalctl -u basaltwater-machine-certificate.service       # machine
```

An Nginx site that you edited is kept, so it does not publish certificates until you
add that location. The server check reports this. Let's Encrypt allows 50 new
certificates per registered domain each week; renewals do not count.

## Server checks and alerts

`basaltwater-headscale-watch.timer` checks the server every 15 minutes. It reports:

- Headscale, a public site or the relay not answering on the server
- a certificate that devices reject, or one that missed its renewal
- a machine's public certificate that stopped renewing or is not published
- public DNS updates that stopped succeeding

Add a destination to receive alerts. Setup and patch accept the same option:

```bash
basaltw patch 192.0.2.10 agent --notify webhook https://hooks.example.net/infra
```

A problem must last 90 seconds, so a backup or restart sends nothing. Basaltwater
sends one notification when the problems change, a reminder each day and one when
all are gone. See [notifications](notifications.md) for destinations and levels.

`basaltw headscale-manage check mesh` prints the same results and adds the view from
the controller. The server cannot report that it is off, or that the router stopped
forwarding.

## Reruns, adoption and interrupted operations

Managed reruns retain native config (including later verified DNS), policy,
database and keys. Only changed relay addresses are updated. Setup verifies the installed version against the managed
manifest and recognizes the reviewed patches. Endpoint and base domain changes
require explicit migration. Use the [controlled upgrade](#controlled-upgrades)
for an existing database and update the Basaltwater controller and server tools
before moving an existing server to 0.29.9.

Existing unmanaged directories, binaries, systemd units, occupied listeners or
conflicting ingress fail closed. Automatic adoption is intentionally unavailable.
Explicit root-reviewed adoption is available through `lib.headscale.adoption`
for the bounded subset below. Do not fabricate a managed manifest. The restore
adapter below accepts managed snapshots only; adoption creates and verifies a
compatible snapshot before publishing ownership.

### Explicit reviewed adoption

`inspect_adoption(config: SetupConfig, package: Path) -> dict` inspects the
explicitly requested network. `adopt_headscale(config, package, review_file,
backup, *, dry_run=False) -> ServerManifest` consumes its reviewed private JSON.
Neither API discovers authority, installs packages, changes native ownership,
rewrites config/policy/DNS, rotates keys, checkpoints data, or starts the daemon.
The only production writes are private journal, backup and ownership metadata.
Supply a reviewed official DEB and retain it privately for recovery. Extraction
uses temporary scratch storage.

Supported adoption requires all of these existing conditions:

- Debian root/service/firewall capabilities and a reviewed amd64 or arm64 package,
  installed package metadata and package hold. `/usr/bin/headscale` and
  `/usr/lib/systemd/system/headscale.service` must match the verified DEB bytes.
  The loaded unit must use that fragment (the Debian `/lib` alias is accepted),
  have no drop-ins or environment inputs, require no daemon reload, and be
  disabled and stopped. Adoption leaves it disabled and stopped.
- Exact default native paths, permissions and ownership described above;
  no symlink components, hardlinked files, writable ancestors or foreign owners.
  Config/policy are 0640 root:headscale; database/keys are 0600 headscale:headscale;
  config directory is 0750 root:headscale and data directory 0700 headscale:headscale.
- Strict JSON config semantically identical to `render_config(config)`, including
  explicit endpoint, relay addresses, prefixes, loopback admin listeners,
  native socket, DERP, policy file path and baseline DNS. Formatting is preserved.
  File policy contents can differ from the fresh default and are preserved
  byte for byte. Existing resolver overrides, split DNS, extra records, foreign
  settings, YAML syntax and database-backed policies require manual migration.
  Adoption does not reset DNS to make an unsupported server fit.
- SQLite integrity and exact schema equality with a fresh database initialized
  by the pinned native scratch validator. No WAL, SHM or rollback journal may
  exist. Native key formats and policy are checked by the existing isolated
  configtest. Native validation never runs against the production database;
  integrity/schema inspection uses read-only SQLite connections.
- Existing Nginx site bytes equal `render_nginx(domain)` at the managed site
  path, successful Nginx validation and active firewall with explicit public
  `80/tcp`, `443/tcp` and `3478/udp` ALLOW rules. Ordinary managed
  preflight also checks actual listeners, competing effective Nginx bindings
  and conventional Cloudflare ingress. Cloud tunnels remain unsupported for
  control hosting. External routing, TLS trust and reachability require explicit
  operator review; local inspection cannot establish those facts.

The schema-1 review has exactly the inspection output's fields: `schema`,
`authority`, `binding`, `files`, `package`, and `firewall`. `binding` is the exact managed
manifest (schema/version/endpoint/base_domain). `files` contains config, original
policy, both native keys, database and Nginx identities: SHA256, device, inode,
UID, GID, mode and size. `package` contains architecture, pinned DEB digest,
installed package identity, exact observed systemd fields, binary/unit identities.
`firewall` retains the exact inspected UFW status for review and comparison.
Treat the document as private operational evidence. Store it as a root-owned
0600 regular file in a root-owned 0700 directory. Review all identities and the
intended same-network authority independently, then change only `authority`
from `false` to JSON `true`. An endpoint lookup or reachable health URL is not
authorization. Extra fields, changed binding or changed observations refuse.

Adoption holds the shared Nginx and native operation locks, journals before
backup, verifies an exact private stopped snapshot, validates config/schema,
and rechecks all reviewed identities before publishing `adoption.json` and
`manifest.json`. The new backup destination must have a root-private parent.
Failures and uncertain publication retain a blocking operation marker and any
completed backup. Preserve these and reconcile actual state before recovery;
never clear the marker and blindly retry. The snapshot includes the original
config/policy/keys/database, a prospective manifest, Nginx and approved review.
It is compatible with the existing managed backup validator/restore API.

Activation is separate: after reviewing the completed backup and external
ingress, ordinary setup with the exact same settings can enable/start the adopted
server through its managed rerun path. That path retains original config, DNS,
policy, keys and data. Dry run checks private review authority and explicit
binding only; it creates no locks, scratch files, backup or metadata and does
not claim native validation or freshness of the review.

For unsupported servers, keep native administration or register an external
endpoint. Stop and disable the native service using its own operating procedure,
take a consistent upstream-native backup of config, policy, keys and database,
retain matching binary/package and independently verify recovery. Review upstream
schema/version migration requirements and explicitly convert on a disposable
copy, preserving endpoint, policy, DNS and identity. Requalify ingress and data
before cutover. Do not delete sidecars or reinitialize data to satisfy adoption.

Use the root-local maintenance commands with a private explicit configuration:

```json
{"version":1,"headscale_domain":"vpn.example.com","headscale_base_domain":"mesh.example.net","headscale_public_ipv4":"192.0.2.10","headscale_public_ipv6":null}
```

All five fields are required. Set a relay address to `null` when the existing
server does not configure it.
No endpoint discovery or unrelated setup options are accepted in this document.

```bash
sudo basaltw headscale-maintenance adopt-inspect --configuration /root/recovery/hosting.json --package /root/recovery/headscale.deb --destination /root/recovery/new-inspection.json
sudo basaltw headscale-maintenance adopt --configuration /root/recovery/hosting.json --package /root/recovery/headscale.deb --review /root/recovery/approved-inspection.json --backup /root/recovery/new-adoption-snapshot --dry-run
sudo basaltw headscale-maintenance adopt --configuration /root/recovery/hosting.json --package /root/recovery/headscale.deb --review /root/recovery/approved-inspection.json --backup /root/recovery/new-adoption-snapshot
```

Inspection writes only the explicitly requested new file, mode 0600, in an
existing root-owned mode-0700 directory; it refuses to overwrite any file.
Review a private copy and change only its authority field as described above.
Stdout contains completion metadata only. Both actions accept `--dry-run`, which
checks private input syntax without native calls or file/lock writes; adoption
also checks the approved binding. Adoption never runs automatically from setup
and is unavailable through portal HTTP actions.

Operations share a private lock and durable `operation.json` marker. Failure or
interruption leaves the marker to block blind retries. The shared Nginx lock
excludes ordinary Nginx reconciliation. Config is tested with actual
`headscale configtest` before atomic replacement. That command initializes
SQLite and private keys, so validation redirects its state into a private
temporary directory and copies existing keys there for native key validation.
It uses a fresh scratch database and cannot migrate or change ownership of the
production database. Headscale environment overrides are removed for the check.
The daemon initializes or migrates production state under its service account
during activation; health verification and the matching-data recovery procedure
cover that separate boundary. Failed native activation
restores the prior config when available and checks native health. First-install
failure stops the service and restores the prior Nginx file; usable certificates
and additive firewall allowances remain. Package installation and firewall rules
are outside config rollback.

After interruption, inspect the marker and actual package/service/config state
through root SSH. Preserve private state before recovery. Reconcile the
persistent service mask, config and database version before removing a marker;
do not merely delete the marker and retry. Restore writes are atomic per file,
not across the entire snapshot: an interrupted restore remains stopped and must
be completed from the same validated snapshot. No automatic purge is provided.

## Backups and recovery

Routine backups and restores run [from the controller](headscale-recovery.md#back-up-and-restore-from-the-controller).
The rest of this section describes the local interfaces below them. The caller must stop the service and observe it stopped before backup, restore
or upgrade. These APIs do not stop a running service implicitly. This freezes
keys/config/policy with the database; SQLite's backup API consolidates committed
WAL content. Snapshots contain config, policy, Noise key, DERP key, manifest and
SQLite, plus version/endpoint binding, SHA256 integrity metadata and recovery
instructions. Directories are 0700 and files 0600. Store snapshots on trusted
private storage; digests detect corruption and do not authenticate an attacker
who can rewrite the entire snapshot. Backups contain credentials and device
identities and must never enter Git or public artifacts.
The bounded native adapter accepts individual files up to 64 MiB; larger
databases require an independently reviewed native backup procedure.

Restore requires an explicit exact `ServerManifest`, matching installed binary
version, consistent endpoint and native layout. All files and hashes, SQLite
integrity and a staged native configtest are validated before restore writes.
It stays stopped unless `activate=True`; activation failure stops it again.
Replacement hosts must first have the matching native package/account/unit,
direct endpoint routing, Nginx/TLS and firewall prepared independently. TLS keys
and Nginx are not included in these private network snapshots. Restore those
through their owning web/TLS recovery procedure and retain root SSH access.
Reconcile revocations made after the snapshot before reopening public ingress.

DNS-node identity, Unbound records/configuration and client enrollment have
[separate recovery procedures](headscale-recovery.md). These snapshots alone do
not recover those services or establish their network binding.

## Controlled upgrades

Setup reports when a managed server runs an earlier reviewed version. Patch it to
install the current one:

```bash
basaltw patch 192.0.2.10 agent --headscale-upgrade
```

Basaltwater downloads and verifies both packages first, takes a snapshot, then
installs the new version and checks it. If that fails, it reinstalls the earlier
package with its own database and starts it again. The two newest snapshots stay in
`/var/lib/basaltwater/headscale/before-upgrade`.

For other packages, use the reviewed interfaces directly.
Follow the [upstream upgrade requirements](https://headscale.net/stable/setup/upgrade/):
review release notes, use latest patches and advance sequentially through minor
versions. `validate_upgrade` checks an explicitly supplied reviewed release
inventory; it does not discover releases or claim a caller's inventory is fresh.
Obtain and review current upstream release metadata and checksums before an
upgrade. The reviewed patches share the same configuration and admin protocol
schema.

`upgrade_headscale` requires verified target and matching recovery DEBs, stopped
service, reviewed release inventory and a new private backup destination. It
captures the preupgrade snapshot before installing the held target package,
tests config and native health, then updates the manifest. Failure stops the
target, installs the verified prior package, restores its matching database,
config, policy and keys, then checks health. A binary-only downgrade is never the
recovery path. Recovery failures retain the backup and blocking operation marker.
Stable native version observations normalize SemVer build metadata such as
`0.29.6+dirty` to `0.29.6`; prerelease labels remain unsupported. This does not
replace the reviewed package digest and exact DEB version/architecture checks.
Selected disposable Debian 13.6 amd64 qualification is recorded in the
[Headscale test record](../testing/headscale.md): the reviewed 0.29.6-to-0.29.7
patch upgrade succeeds, and a controlled post-start failure after a newer native
database write recovers the exact prior binary with its matching database,
config, policy and keys, reaches native health, and permits independent guard
reconciliation. A stopped control snapshot restored onto a replacement control
host also preserves the endpoint, Noise/DERP keys, and original client identities
and connectivity through cutover. The old server was stopped before replacement
activation, and the replacement was stopped before the original resumed. This
does not qualify full sequential-minor migrations, arm64, native Tailscale state
portability, off-physical-host disaster recovery, trust-anchor aging, power loss,
or every interruption boundary.

## Reusable Python interfaces

These APIs support the [root maintenance commands](headscale-recovery.md).
Paths use `pathlib.Path`.

| Module | Interfaces |
| --- | --- |
| [`web.headscale_steps`](../../web/headscale_steps.py) | `configure_headscale(config: SetupConfig) -> None` |
| [`lib.headscale.server`](../../lib/headscale/server.py) | `ServerPaths`, `ServerManifest(schema, version, endpoint, base_domain)`, `Release(version, architecture, sha256)`, `INSTALL_VERSION`, `REVIEWED_SHA256` |
| `lib.headscale.server` | `render_config(config, paths=ServerPaths()) -> str`, `render_nginx(domain, *, tls=True) -> str`, `manifest_for(config, version=INSTALL_VERSION) -> ServerManifest`, `load_manifest(paths) -> ServerManifest \| None`, `preflight(config, paths) -> ServerManifest \| None` |
| `lib.headscale.server` | `configtest(path)`, `health(paths)`, `stopped()`, `installed_version() -> str`, `verify_package(package, release)`, `install_deb(package, release)`, `publish_config(content, paths, *, gid)` |
| `lib.headscale.server` | `require_capabilities(*, firewall=False)`, `runtime_operation(paths, kind)`, `private_directory(path, *, uid=0, gid=0, mode=0o700)`, `regular_bytes(path) -> bytes`, `version_tuple(version) -> tuple[int, int, int]` |
| [`lib.headscale.backup`](../../lib/headscale/backup.py) | `snapshot_files(paths) -> dict[str, Path]`, `backup_headscale(destination, *, paths=ServerPaths()) -> ServerManifest` |
| `lib.headscale.backup` | `validate_backup(source, *, expected, paths=ServerPaths()) -> dict[str, bytes]`, `restore_headscale(source, *, expected, paths=ServerPaths(), activate=False)` |
| `lib.headscale.backup` | `validate_upgrade(current, target, *, reviewed_releases)`, `upgrade_headscale(target_package, recovery_package, backup, *, current, target, reviewed_releases, paths=ServerPaths())` |
| [`lib.headscale.adoption`](../../lib/headscale/adoption.py) | `inspect_adoption(config, package) -> dict`, `adopt_headscale(config, package, review_file, backup, *, dry_run=False) -> ServerManifest` |

Adoption alone supplies `expected_database_schema=paths.data / "db.sqlite"`
to `configtest`; other callers retain its existing behavior. This optional
read-only comparison against scratch schema is the narrow server-helper change
needed to reject foreign databases without migrating production data.
The scratch comparison reads its committed WAL; production schema inspection
remains immutable and never checkpoints or reconstructs production state.

Low-level mutation helpers require root and caller-held `runtime_operation`;
`configure_headscale`, backup, restore and upgrade enforce their own capability
checks/operation scope. Do not expose bytes returned by backup validation to a
portal or logs. The focused modules are included in the network test suite.

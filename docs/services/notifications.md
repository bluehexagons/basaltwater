# Notifications

Basaltwater can send setup, maintenance, security, storage, and CI/CD events to
webhooks or local mail. Targets and the delivery level are saved per managed
system and reused by scheduled jobs.

Native Windows supports webhooks for setup and refresh results. See
[Windows setup webhooks](../workstations/windows-install.md#setup-webhooks)
for its flags, certificate handling and delivery behavior.

## Quick start

Configure one or more repeatable targets:

```bash
basaltw setup server_lite fileserver admin \
  --notify webhook https://hooks.example.net/infra \
  --notify mailbox ops@example.com \
  --notification-level normal
```

| Target | Value | Delivery |
| --- | --- | --- |
| `webhook` | `http://` or `https://` URL | Schema-version-2 JSON `POST` |
| `web-panel` | HTTPS panel bearer link | Same as a recognized panel webhook, with link validation |
| `lan-panel` | HTTPS panel bearer link with a private IP | Same webhook delivery, with first-use enrollment during setup |
| `mailbox` | Email address | Target machine's `mail` command and local mail transport |

Use `basaltw info HOST` to check the saved target count and delivery level.
Use `basaltw cmd HOST` to inspect the reconstructed setup command. Displayed
commands replace webhook URLs with `https://REPLACE_WITH_WEBHOOK_URL`; insert
the real target before replaying a command. The saved target remains available
to scheduled notification jobs.

By default, HTTPS webhook delivery tries the system certificate store first and
trusts valid self-signed certificates (and self-signed chains) after minimal
sanity checks: valid cryptographic signature, valid `notBefore`/`notAfter`
dates, matching hostname or IP SAN, `serverAuth` purpose, and TLS 1.2 or newer.
Expired, not-yet-valid, hostname/IP-mismatched, wrong-purpose, or tampered
certificates are rejected without sending webhook credentials or payloads.
For each host and port, the sender remembers the verified leaf fingerprint.
For a directly self-signed receiver it also records the public key fingerprint.
A valid renewal using that key works automatically. On upgrade, the sender
learns the key from the original matching leaf during setup or delivery. Until
it learns the key, or if OpenSSL is unavailable, the sender requires an
exact certificate match. An unrecognized key or a changed
leaf in an unpinned private chain stops delivery, including retries.
An unreadable, unsafe or full trust store also stops new enrollment.
The store holds up to 256 origins per Linux sender. Expiry within 14 days,
non-private addresses and unpinned private chains still produce warnings.

With the default HTTPS policy, setup checks generic HTTPS listeners even
when the notification level suppresses a success event. This TLS handshake
sends no HTTP request, webhook path, bearer token or event. It lets senders
learn a self-signed key before the first alert. A level of `off` skips the
check. Use `basaltw notify test --probe-only` for a check without enrollment.

Basaltwater's Nginx deployment generator keeps a directly self-signed
listener's matching private key when reissuing its certificate during setup
or deployment. It can recreate a missing certificate from that key. If only
the certificate remains, restore the key from backup before reissuing.
For a third-party receiver, configure its own renewal process
to retain the key or enroll a CA. Basaltwater panels with a VM-local CA
[renew automatically](internal-web-security.md#automatic-certificate-renewal)
and can rotate their server keys without changing the enrolled CA.

First contact relies on the network. For planned key rotation verify the new
certificate independently, supply the new PEM or issuing CA on each sender,
then test delivery. For panels use a verified CA link. A trusted CA permits
routine renewal without relying on the fallback. Check queued events and
keep another alert path working during the switch. Investigate unexpected
changes before approving a new identity.

Use `--notification-strict-https` to require system or configured CA
verification without self-signed fallback. For a private CA, install its
verified public certificate in the sender's trust store or pass
`--notification-ca-file /etc/basaltwater/receiver-ca.pem` to enable strict
verification with an additional sender-local CA bundle. An explicit strict
policy, CA file, or panel pin disables self-signed fallback and makes
verification errors delivery failures.
Keep the file and its directory under the control of the account that manages
sender trust. The bundle adds trust for notification webhooks alongside the
system CAs. Use `--notification-ca-file ''` to clear the saved bundle path.

An explicitly saved opt-out remains in effect. Use
`--notification-allow-unverified-https` (or `--no-notification-strict-https`)
to disable certificate and hostname verification completely. Clear any saved CA
bundle in the same command. The policy applies to setup and scheduled
notifications. Tokenless HTTP targets remain available on trusted networks.
The setup summary labels HTTP webhooks as unencrypted and shows the certificate
verification policy next to each HTTPS webhook.

## CachyOS workstation webhooks

The local `agent_cachyos` profile supports webhook notifications for setup
completion and failure, including setup repeated by `refresh`. It rejects
`mailbox`. The optional weekly cleanup service also uses these destinations.
Include targets in your initial selection:

```fish
basaltw setup agent_cachyos localhost --node --python --git-lfs --codex \
  --notify webhook 'https://hooks.example.net/infra' \
  --notification-level normal
```

The JSON payload, bearer-token URL fragment, retries, and delivery levels below
apply to CachyOS webhooks too. Dry runs send nothing. Setup failures report the
failing phase and exception type, retaining detailed output locally.
Successful setup stores webhook URLs and policy in the private user-owned
local selection and receipt; displayed refresh commands redact URLs. Use
`refresh`, rather than generic remote-host `patch`, `info`, or `cmd`, to retain
or change that selection. See [CachyOS notification maintenance](../workstations/cachyos-refresh.md#webhook-notifications)
for adding targets to an existing setup, disabling delivery, and replacing targets.

## Manage notifications on the sender

Run these commands on the configured machine. On CachyOS use the desktop
account. On Debian use root for changes and run status as the account that
sent the event. Each account has a separate delivery history and retry queue.
Updates on a Debian sender do not edit an independent controller's saved
setup. Keep that controller in sync before deploying again.

```bash
basaltw notify list
basaltw notify status
basaltw notify trust list
basaltw notify test --probe-only
basaltw notify test 1
```

Numbers come from the current list. The first three commands work offline.
Status shows each target's last success, failure category and time, pending
count and the total number discarded by this account. A TLS probe verifies
the origin with no HTTP request to the webhook, bearer token or event.
It skips mailboxes and HTTP. A missing hash-pinned CA can still require
downloading the public PEM. Probes check existing trust without enrolling
a first-use LAN pin or recording a self-signed certificate.

**A test without `--probe-only` sends a real event.** Omit the number to test
all enabled destinations. Tests bypass severity and event filters, respect
disabled destinations and global `off`, and can enroll a LAN CA like setup.
They are not queued. Treat acceptance as transport evidence only.

```bash
basaltw notify add web-panel
basaltw notify replace 1 webhook
basaltw notify filter 1 'maintenance.*' 'security.*' setup
basaltw notify disable 1
basaltw notify enable 1
basaltw notify filter 1 '*'
basaltw notify remove 1
basaltw notify trust renew 2 --sha256 HASH
```

These are independent examples. Recheck numbers after edits. Add and replace
prompt for the target, keeping URLs out of command history. Supported kinds
are `webhook`, `web-panel`, `lan-panel` and, on Debian, `mailbox`. A filter
allows exact event types and prefixes ending in `*`. Use the job name for
events without a separate type. Filters apply in addition to the delivery
level. Replacement through this command retains the previous filter.
The weekly report uses `maintenance.cachyos.cleanup` and a failed CachyOS
package upgrade uses `maintenance.cachyos.update`.

For renewal, obtain the **PEM file** SHA-256 independently from the panel
console. The displayed certificate fingerprint hashes DER and differs from
the PEM file hash. Renewal verifies the download and the HTTPS listener before
changing that saved target to an explicit pin. Other targets and the system
trust store stay unchanged.

### Retry interrupted deliveries

Setup with notification targets installs a five-minute systemd timer on
supported hosts. The CachyOS user timer runs during the desktop session.
Debian schedules separate root and configured-account workers. Run
`basaltw notify flush` for due events or `basaltw notify flush --force` to
retry early. Both commands can deliver real events. Each pass attempts up to
ten events with increasing delays capped at an hour.

After immediate retries, connection errors and retryable HTTP responses
queue the failed webhook only. TLS errors, permanent HTTP failures and mail
are excluded. Retries preserve event IDs. Receivers should deduplicate them.
The next accepted panel event can report previous failures to that same
panel. Delivery history does not rewrite the original setup receipt.

Private delivery state contains event payloads, which can include sensitive
details. The queue stores destination hashes without copying receiver URLs.
It holds at most 100 events of up to 128 KiB each. The worker drops expired
events after seven days and rejects changed destinations or TLS settings.
Disabled or filtered events wait until allowed or expired. A newer event with
the same type and deduplication key supersedes a pending one. The queue lives
in `notification-delivery/delivery.json` under the CachyOS setup state,
Debian root's `/var/lib/basaltwater`, or the Debian user's
`~/.local/state/basaltwater`.

## Send notifications to a Basaltwater web panel

The web panel can receive and display notifications from other managed
machines. The receiver is disabled by default and requires HTTPS.
Install the panel first if it is not already present; see
[Install and sign in](web-panel.md#install-and-sign-in).

### 1. Enable the receiver

On the controller, patch the machine that hosts the panel:

```bash
basaltw patch panel.example agent \
  --web-panel \
  --ssl \
  --web-panel-notification-ingest
```

The endpoint uses a fixed path on the same origin as the panel:

```text
https://panel.example/api/v1/notifications
```

Setup creates a bearer token on the panel host. On the administrator panel,
open **Notifications** and expand **Reveal full sender link** to copy the
complete target. Use a trusted panel session. If the panel verified its local
CA, the link ends with `.ca-sha256=` and the SHA-256 of the public PEM file.
Confirm that hash over SSH or at the panel console with
`sha256sum /srv/basaltwater/web/basaltwater-ca.crt`. A hash copied from a
page opened past a certificate warning cannot authenticate the receiver.
For scripted workflows, read the token on the panel host with
`sudo`:

```bash
sudo cat /etc/basaltwater/web-panel/notification-ingest.token
```

### 2. Configure each sender

Use `--notify webhook -` to paste the complete link, including its CA hash
when present, at a hidden terminal prompt. This keeps the URL out of shell
history and process arguments. The prompt requires a terminal and also
runs when explicitly requested during a dry run. Repeat the option for each
link. A Debian patch that specifies any target replaces the saved list, so
include every webhook and mailbox you want to keep. Literal URLs remain
supported for scripted setups.

```bash
basaltw patch sender.example agent \
  --notification-strict-https \
  --notify webhook -
```

For a private panel CA, the link has the form
`https://panel.example/api/v1/notifications#TOKEN.ca-sha256=FILE_HASH`.
Setup fetches only the public
`/basaltwater-ca.crt` from that host on HTTP port 8442. No token, webhook
path or event goes to this port. The sender rejects redirects and checks the
file against the 64 lowercase hexadecimal digits in the link. It verifies
the HTTPS certificate and hostname using only that CA, even if verification
is disabled for other targets. Only the token goes into the bearer header.
The entire fragment stays out of the request path.

With a `warning` or `error` threshold, successful setup still checks and
caches the CA. Setup checks the HTTPS listener with a HEAD request to the
origin root. The probe carries no event, bearer token, or webhook query.
Any HTTP response confirms the verified HTTPS connection. Setup reports
connection or certificate failures, and the first qualifying event tests
the bearer token and ingest path. Dry runs and `off` skip the check.

The sender saves only the public PEM in a hash-named JSON cache under
`/var/cache` for root setup or `~/.cache/basaltwater` for user setup.
Later deliveries check the cached bytes again. A missing cache triggers a
new download. A mismatch stops delivery. Investigate unexpected changes
before removing a damaged cache entry. Renewing a server certificate under
the same CA needs no sender change. After CA rotation, verify the new hash
and **replace** the old target to avoid duplicate delivery attempts.

Upgrade the sender before using a link with a CA hash. If port 8442 is
unavailable, use a token-only link and install the verified CA on the sender
or supply its absolute PEM path with `--notification-ca-file`. Use a hostname
or IP covered by the certificate. [VM CA trust](client-ca-trust.md)

### Upgrade a saved token-only link

Setup, refresh and scheduled jobs recognize an HTTPS webhook with the exact
`/api/v1/notifications` path, no query and a valid bearer fragment as a web
panel. Existing commands and saved targets keep their compatible webhook
spelling. Use `--notify web-panel -` to require this link format at entry.

For a private IP on a trusted LAN, setup and refresh reuse an existing origin
pin or try system trust first. If the issuer is unknown or self-signed, they
automatically [enroll the panel CA](#enroll-on-a-trusted-lan). If port 8442 is
not available and the receiver serves a valid self-signed certificate directly,
the default policy verifies and trusts that self-signed certificate with sanity
checks and remembers its key. A subsequent automatic CA download cannot
override this identity.
A previously saved LAN pin is never bypassed if the
receiver certificate stops matching it. The first download relies on the
security of that LAN. On an untrusted network, use a verified hash or
`--notification-strict-https` before refresh. Explicit TLS settings and CA
files disable automatic enrollment. Scheduled jobs never enroll a LAN CA.
Dry runs and level `off` skip network checks.

If a Debian sender reports a certificate verification failure after a
refresh, check the panel hostname and issuer. For a private panel CA, get
the public PEM file hash from the trusted panel console or SSH as above.
On the controller with the saved setup, substitute that hash for `HASH`:

```bash
basaltw patch sender.example agent --notification-panel-ca-sha256 panel.example HASH
```

Use the panel hostname or IP as saved, without a scheme or port. The patch
keeps the token and other destinations, and can also rotate an existing pin.
It requires exactly one matching HTTPS panel bearer link and cannot be
combined with `--notify`. Check delivery after the patch. A mistyped hash
blocks delivery until corrected. Never trust a hash obtained solely from
the unauthenticated download.

Local Debian refresh replays the target's saved pin. A separate controller
can still have an older token-only link. Update that controller's saved
configuration with the same patch before using it to manage the sender again.

### Enroll on a trusted LAN

For a panel you control on a trusted LAN, setup can enroll its CA from a
token-only link. The link must use a private IPv4 or unique-local IPv6 address
covered by the panel's certificate. Update Basaltwater, then run setup with
`--notify lan-panel -` and paste the link at the hidden prompt. To change the
setting on a saved Debian sender, use `basaltw patch sender.example agent --notify lan-panel -`
and include all other destinations you want to keep. On CachyOS, use
`basaltw refresh --notify lan-panel -`.

The sender fetches the public CA over port 8442 and verifies the HTTPS
listener against it before saving a pin for that address and port. This
first connection relies on the LAN to reach the intended receiver. Use the
independently verified hash when the network is shared or untrusted. Links
that already include a hash continue to use it.

Debian stores LAN pins under `/etc/basaltwater/notification-trust`. User
setup stores them under `~/.local/state/basaltwater/notification-trust`.
Explicit `lan-panel` jobs require an existing pin, and setup reuses it on reruns.
After a CA rotation, supply a full link with the newly verified hash. The
system trust store is unaffected.

### 3. Verify delivery

Open the panel and check **Notifications** after the sender's setup finishes.
The setup result uses the newly saved target. Repeated delivery attempts with
the same event ID appear only once. Active alerts and history show suggested
actions alongside the report. Expand **Security findings** for the scan window
and structured evidence. The panel displays timestamps with timezone offsets
in your browser's local time. Hover over a time to see the sender's original
value. Older evidence without an offset remains in the sender's local time.

For enablement, disablement, rotation, retention, and API limits, see
[Web panel notification ingest](web-panel-events-reference.md#notification-ingest).

> Treat the full fragment-bearing URL as a credential. Do not paste it into
> tickets, logs, or shared terminal output. It remains in the sender's saved
> setup state because scheduled jobs need it. Scheduled jobs also receive a
> root-owned `/etc/basaltwater/notifications.json` subset on Debian containing the
> notification targets, level, and HTTPS policy, so they do not need access to
> the full root-only setup state. Setup reconciles the shared `/etc/basaltwater`
> directory to `root:root` mode `0755` for service traversal. The subset itself
> remains `root:<configured user's primary group>` mode `0640`, or root-only
> mode `0600` until that account exists. Re-running setup repairs a directory
> previously created with mode `0700`; symlinked, non-root-owned, or
> group/world-writable configuration directories are rejected.

## Choose a delivery level

`--notification-level` controls outbound webhook and mailbox volume. It does
not remove local service logs, setup history, audit records, or panel data.

| Level | Outbound events |
| --- | --- |
| `verbose` | Every event a job produces, including routine successes |
| `normal` | Setup completion plus actionable warnings, failures, repairs, and recoveries (default) |
| `warning` | Warnings, errors, firing incidents, and their recoveries |
| `error` | Errors and the recoveries required to close firing incidents |
| `off` | None; targets remain saved and local records continue |

Examples:

```bash
# High-signal production alerts
basaltw patch fileserver admin --notification-level warning

# Include successful maintenance runs
basaltw patch buildbox agent --notification-level verbose

# Temporarily stop outbound delivery without deleting targets
basaltw patch labbox agent --notification-level off
```

A later patch that omits the flag preserves the saved level.

## Events and expected volume

Configured targets are used by:

- APT, Node.js, uv, and Gogs updates;
- restart checks, cleanup, and security monitoring;
- sync, parity, and storage operations; and
- CI/CD executors.

At the default `normal` level, routine starts and successful scheduled sync,
scrub, Node update, and CI/CD runs stay local. Failures and recoveries are sent.
Initial sync or parity performed by setup is represented by the setup result,
not a second notification based on pre-setup state.

### Interpret security events

| Event | Meaning | Suggested response |
| --- | --- | --- |
| Protected-file audit finding | Evidence names the affected control, path, actor, operation, and executable when available; it is not proof of compromise | Compare the evidence with approved work |
| Kernel module activity | Auditd recorded module operations, including failed attempts. The report includes names, results, executables, and audit login identities when recorded | Compare the timing with boot, service startup, and maintenance logs. An unset login identity can occur during automatic loading |
| SSH failures or account lockout | Failures are grouped by source, user, and method; lockouts are warnings | Check the source and affected account |
| fail2ban ban | A source address was banned by a named jail | Investigate repeated or unexpected sources |
| Monitoring source unavailable | auditd, fail2ban, or the SSH journal could not be read | Restore the named source; recovery is sent once |
| Source retention gap | The cursor predates the oldest retained entry in the named log. The report shows the affected interval and the oldest entry observed | Check archived logs for the uncovered interval and review retention |

Routine sudo audit hits, fail2ban ban expirations, and missing optional security
components do not notify by themselves. Audit events recorded during a
Basaltwater setup window are treated as expected maintenance; the setup result
records that work. The monitor holds its cursor while a required source is
unavailable so events are not silently skipped.

During catch-up, the monitor reports each newly uncovered source and includes
the interval through its observed retention boundary. It logs every affected
scan window locally. Extensions of the same continuous gap are combined into
at most one update every 24 hours per source. Failed attempts follow the same
interval because a report can reach some targets before another target fails.
Separate gaps and findings from retained logs still notify promptly.

## Webhook API

Webhook payloads use schema version 2:

```json
{
  "schema_version": 2,
  "event": {
    "id": "629ae4a98e8b4e55aec19fd969666a0e",
    "occurred_at": "2026-09-03T10:00:00+00:00",
    "type": "security.source_health",
    "state": "resolved",
    "status": "info",
    "deduplication_key": "security_monitor:source-health"
  },
  "operator": {
    "subject": "Security source recovered",
    "job": "security_monitor",
    "system": "fileserver",
    "what_happened": "Auditd is readable again",
    "suggested_actions": ["No action is required"],
    "details": ""
  },
  "data": {}
}
```

| Field | Receiver use |
| --- | --- |
| `event.id` | Idempotency; retries keep the same value and `X-Basaltwater-Event-ID` header |
| `event.type`, `state`, `status` | Routing, filtering, and incident state |
| `event.deduplication_key` | Group related firing and recovery events |
| `operator` | Stable, directly renderable operator context |
| `data` | Producer-specific structured facts |

Security-monitor `data` can include the collection window, counts, source
health, SSH summaries, and audit evidence. Receivers should use typed fields
instead of parsing prose.

## Delivery and troubleshooting

| Condition | Behavior |
| --- | --- |
| HTTP 2xx | Accepted |
| Connection failure or HTTP 408, 425, 429, 500, 502, 503, 504 | Two bounded retries; numeric `Retry-After` honored up to 30 seconds |
| Redirect | Rejected to avoid forwarding credentials |
| Other HTTP, TLS, or mailbox failure | Not retried |
| Attempt duration | 30-second timeout per webhook attempt |

Delivery is best effort and does not change the underlying job result.
Incomplete delivery is logged. Invalid saved targets are skipped without
disabling other targets.

Setup follows the same best-effort rule. Remote step failures include the
step number and exception type. Inspect the original setup output for
details. If the completion or failure notification cannot be delivered (or if
an accepted self-signed certificate triggers a suspicious-certificate warning),
setup prints the redacted target (`scheme://host[:port]` or `*@domain`), the
specific failure or warning reason (such as HTTP status code, connection error,
certificate expiry/SAN mismatch, or port 8442 download error), and the next
command or flag to resolve it, while keeping URL paths, queries, and bearer
tokens redacted. Run `basaltw notify test --probe-only` or `basaltw notify test`
on the sender to inspect individual receivers.

Common checks:

- Install and configure a local MTA before relying on mailbox alerts.
- Confirm the effective level with `basaltw info HOST`.
- Check local job logs when the level suppresses routine success events.
- Re-run setup or patch after correcting an invalid target; malformed schemes,
  addresses, empty values, and unknown target types fail validation early.

Setup summaries redact webhook paths, queries, fragments, and mailbox local
parts. Identical repeated targets are normalized and notified only once.

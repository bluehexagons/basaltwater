# Guacamole administration and troubleshooting

[Topic index](guacamole.md)

## Access and lifetime

Nginx authenticates both HTTP requests and the WebSocket upgrade using the
panel's existing Basic Auth. The backend requires the proxy's authenticated
identity, HTTPS transport, a configured host, matching Origin on actions and
WebSocket upgrades, and CSRF on state-changing requests. Desktop responses are
not cached and cannot be framed by another site. JavaScript is served locally;
desktop pages have their own CSP without relaxing other panel pages.

The connect action creates one random attachment capability, valid for 30
seconds and claimable once. The Unix password is discarded after the native
handshake or when the unused attachment expires. The capability appears only
in the initial WebSocket URL; access logs retain only the existing
privacy-preserving authentication-failure records, and no Unix password is
included in a URL. Refreshing releases this page's connection; sign into XRDP
again to reconnect. An active connection in another tab must still be disconnected
explicitly. Logged-out, replaced and expired sessions do not block a new login.

Connections expire after one hour, or ten minutes without accepted control
input or a control action. Network pings and display updates do not extend
user inactivity. An observation-only connection therefore expires after ten
minutes unless a control action occurs. Expiry leaves desktop applications running
and releases browser input while keeping saved agent permission.

The page displays the remaining session and inactivity limits. Select
**Observe only** to deliberately continue observing. Status polling does not
renew inactivity or extend the one-hour limit, and an expired session cannot
be revived with a late control action.

Changing the panel password prevents new connections but does not revoke an
already upgraded WebSocket. Use **Disconnect**, or restart
`basaltwater-guacamole.service`, to revoke it immediately. Removing Guacamole
stops active tunnels. No passwords or screen contents are retained in audit
logs. Screen contents are visible to anyone with the panel credential and a
valid Unix account login.

## Installation and service isolation

Setup selects the highest compatible stable Guacamole runtime version from
[the dedicated build repository](https://github.com/bluehexagons/basaltwater-guacamole).
Maintainers run the workflow manually to check for a new Apache release. CI
verifies the Apache source signatures and builds and tests RDP, SSH and the
JavaScript client together for Debian 13 amd64. Historical arm64 downloads are
outside the supported platform.

Setup verifies the SHA-256 from GitHub's release API against the specific
versioned asset and checks the Debian package name, version and architecture.
APT installs the package's declared runtime libraries; Python aiohttp also comes
from Debian APT. Compilers and development headers stay in build CI. No Java,
Tomcat, database, Docker daemon or VNC server is installed. The gateway uses
Debian's FreeRDP 3 packages; upstream labels FreeRDP 3 support experimental.

Each binary release lives in its own directory under `/opt/basaltwater-guacamole`.
Setup reruns check for compatible releases, reuse a verified installed package
when it is current and keep the configured build when the release lookup is
unavailable. A verified new package is installed alongside the old one so
recovery can restart the old runtime if activation fails. The gateway uses the
JavaScript and native daemon from the same build. Updates activate during
setup, when restarting the gateway may disconnect active sessions. Debian
runtime libraries continue under the normal system update policy.
An incomplete, unmanaged, writable or unsafe linked release stops setup.

The gateway and RDP relay run as the configured non-root account with systemd hardening.
`basaltwater-guacamole.service` runs `guacd` and the browser tunnel in a private
network namespace. The namespace contains only local gateway, RDP and SSH relay
ports. It has no route to the host's network or arbitrary remote machines.
`basaltwater-guacamole-rdp.service` provides an account-private Unix socket
which forwards only to the host's `127.0.0.1:3389` XRDP listener. Nginx reaches
the HTTP application through a separate Unix socket restricted to the account
and its web-service group. No raw Guacamole port is exposed on the host.

Assess FreeRDP advisory impact against this fixed, certificate-pinned XRDP
destination and the gateway's connection settings. The managed connection
disables audio playback and input and does not enable smart-card redirection.
Check Debian's fixed versions for the installed suite, since a new Guacamole
runtime build still uses the host's FreeRDP libraries.
[Debian FreeRDP security tracker](https://security-tracker.debian.org/tracker/source-package/freerdp3)

Debian's Trixie backports publish FreeRDP `3.34.1+dfsg-2~bpo13+1` for amd64.
Guacamole `1.6.0-bw3` crashed with that library before reaching XRDP.
Guacamole `1.6.0-bw4` backports the Apache graphics initialization fix planned
for 1.6.1. In a disposable Trixie amd64 container, `bw4` completed a
certificate-pinned TLS login, rendered, accepted keyboard input, and rejoined
the same XRDP session with both FreeRDP `3.15.0+dfsg-2.1+deb13u3` and
`3.34.1+dfsg-2~bpo13+1`, using XRDP `0.10.7-1~bpo13+1`.
[Debian Backports package details](https://packages.debian.org/trixie-backports/libfreerdp3-3)
[Apache Guacamole compatibility fix](https://github.com/apache/guacamole-server/pull/713)

Assess security coverage separately from the compatibility result. For
GHSA-j42h-58pj-5pfj, Debian records a fix in Sid `3.35.1+dfsg-1` and marks
Trixie `3.15.0+dfsg-2.1+deb13u3` affected. The qualified Trixie backport has
no verified fix for this advisory. The vendor advisory is unavailable, so
applicability to Guacamole's RDP client is still unverified. Keep the
certificate-pinned local XRDP destination. When a corrected Trixie package
becomes available, rerun the native login, rendering, input, and reconnect
checks with the new FreeRDP and WinPR libraries before rollout.
[Debian tracker](https://security-tracker.debian.org/tracker/source-package/freerdp3) ·
[FreeRDP 3.35.1 release](https://github.com/FreeRDP/FreeRDP/releases/tag/3.35.1)

For a planned migration to the previously qualified backport, reconcile any
earlier Guacamole runtime during a maintenance window. Verify that the
backport-capable build is active before updating the libraries. With the
official `trixie-backports` source enabled, simulate the targeted update and
review the selected packages first.

```bash
apt-get -s install --no-install-recommends --no-remove \
  libfreerdp3-3/trixie-backports \
  libfreerdp-client3-3/trixie-backports \
  libwinpr3-3/trixie-backports
```

If the selected versions match the qualified versions and the transaction
changes only the expected libraries and dependencies, apply it with `sudo`
and without `-s`. Restart `basaltwater-guacamole.service` so new sessions use
the updated libraries. Verify a login and reconnect through the deployed
gateway. Rolling back to a pre-`bw4` 1.6.0 runtime also requires restoring the
three compatible FreeRDP and WinPR libraries together. A Guacamole package
update alone leaves the installed FreeRDP version unchanged.

The private namespace also relays port 2222 to
`/run/basaltwater-guacamole-ssh/ssh.sock`. The
`basaltwater-guacamole-ssh.socket` unit accepts at most two connections on that
account-only Unix socket; it opens no host TCP listener. Each connection starts
OpenSSH in inetd mode through `basaltwater-guacamole-ssh@.service`.
OpenSSH performs the normal PAM account/password/session checks, drops to the
configured user and creates its PTY. This login service begins as root, like
the public SSH daemon, because a normal Unix login must establish the user's
groups and permissions. It does not inherit the gateway's read-only home or
privilege restrictions. It permits only the configured non-root account,
requires a nonempty Unix password, and disables SSH forwarding and user RCs.
Its one-hour service limit also bounds a shell if the gateway fails.

Setup disables SSH compression on this private endpoint to avoid the affected
code path for CVE-2026-106585. The separate, password-only configuration keeps
GSSAPI authentication off on Trixie, addressing CVE-2026-106555 for this endpoint.
Reconcile the saved Guacamole setup during a maintenance window to apply the
compression policy to an existing gateway. Track the host's OpenSSH packages
and public SSH policy separately. The native Guacamole SSH client uses Debian's
`libssh2-1t64`, while this private server uses `openssh-server`. Include a fresh
browser console login when qualifying an OpenSSH server update on a gateway.
[Debian SSH update procedure](../operations/ssh-hardening-and-diagnostics.md#openssh-security-updates-on-debian) ·
[Debian libssh2 tracker](https://security-tracker.debian.org/tracker/source-package/libssh2) ·
[Debian OpenSSH security tracker](https://security-tracker.debian.org/tracker/source-package/openssh)

Completed login instances are unloaded even when OpenSSH exits unsuccessfully,
as it does when a client abandons login. This prevents per-connection failures
from accumulating in `systemctl --failed`. Their exit results remain in the
system journal; the persistent socket and gateway retain normal failed-state
reporting.

The endpoint uses `/etc/basaltwater/guacamole-sshd.conf`, independent of
`/etc/ssh/sshd_config`; public key-only SSH policy is unchanged. Setup creates
a dedicated root-private Ed25519 host key under
`/etc/basaltwater/guacamole-ssh/` and pins its public key in the gateway
configuration. Passwords stay in memory for the SSH handshake. The gateway
cannot select another host, port, account, private key or startup command.
Removing Guacamole stops the private socket and active login instances and
removes its configuration; the host key is retained for a later reinstall.
Orderly service stops revoke sessions and release held browser keys/buttons
before terminating native children. Forced termination cannot guarantee input
release, but the supervisor expires browser ownership. Saved agent permission
survives either shutdown path. Disconnect before maintenance when possible.

The gateway and RDP relay report readiness to systemd only after their listeners are
established. The gateway additionally waits for `guacd` to listen. Setup waits
for this notification inside the existing grouped unit transaction, so startup
failure restores prior service definitions and activation state. On activation
failure, setup also restores the prior non-secret gateway configuration and
reloads an active restored gateway. Interrupted or failed rollback still needs
the normal [transaction recovery](../operations/transaction-recovery.md) workflow.

An upgrade can temporarily leave the new runtime rejecting the previous gateway
configuration. Systemd reports that failed service as `activating` with substate
`auto-restart` while waiting to retry. Setup accepts this state and installs the
new configuration and units; it does not require manually stopping the gateway.
Actual startup, shutdown or reload transitions still block a transaction, and
the error includes the observed load, active and substate values.

The gateway pins the configured XRDP certificate's SHA-256 fingerprint.
Certificate verification is not disabled. After changing the XRDP certificate,
rerun the saved setup or patch with `--guacamole` to update the pin.

## Diagnose and remove

```bash
sudo systemctl status basaltwater-guacamole.service basaltwater-guacamole-rdp.service
sudo systemctl status basaltwater-guacamole-ssh.socket
sudo journalctl -u basaltwater-guacamole.service -n 50 --no-pager
sudo nginx -t
basaltw desktop doctor
```

Run desktop commands as the desktop owner. A login failure can mean an incorrect
Unix password, a changed XRDP certificate, or an unhealthy shared desktop.
Console login failures can also mean a locked/expired Unix account, PAM policy,
or an unhealthy private SSH socket. Inspect the socket and login units rather
than enabling password authentication on the public SSH listener.
Missing/private sockets, failed namespace setup, and missing native libraries
are service readiness failures. Native protocol logs are suppressed to keep
credentials and desktop contents private; service errors provide bounded generic
readiness messages. Existing XRDP diagnostics remain available.

For a shareable JSON report, run
`python3 scripts/collect_guacamole_diagnostics.py` from a Basaltwater checkout as
the desktop owner. Run `sudo -v` first to allow the collector's noninteractive
log reads. Redirect the output to a private file (for example, set `umask 077`
before redirecting to `guacamole-diagnostics.json`). The collector records
bounded gateway, private SSH and XRDP logs, desktop state, package versions
(including the native SSH backend) and desktop/console source hashes.
If run as root, it reads the managed desktop owner from root-owned configuration
and queries status as that account. When the orchestration CLI is absent, it
uses the installed desktop runtime directly.
It does not restart services or collect screenshots, password files, environment
dumps or secret configuration. Review the output before sharing; credential
redaction is best effort, and log text may contain private account or host names.

```bash
basaltw patch 192.168.1.50 agent --no-guacamole
```

Removal preserves the native package and desktop; it does not remove runtime
libraries or reset Unix passwords. Stopping browser access releases its control;
saved agent permission is preserved. A successful rerun
reconciles services and browser ingress. Setup refuses unmanaged service files.
It checks managed configuration before changing browser ingress during removal.

Validation covers configuration round trips, verified binary integrity and package
selection, native builds in release CI, origin/identity/CSRF checks, attachment
replay and expiry,
protocol framing, view-only enforcement and cooperative takeover. Browser
rendering can be tested with a synthetic desktop; that alone does not establish
real XRDP reconnect, keyboard-layout, GPU-editor or native-client coexistence
behavior. Qualify those paths on a disposable desktop VM before relying on them
for interactive work.

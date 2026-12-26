# Headscale and Unbound qualification

The [project plan](../plans/headscale.md#remaining-qualification) defines the
remaining scope. Selected native cases use disposable Debian 13 amd64 control,
DNS and peer environments with private HTTPS. Raw evidence and real endpoints
stay private.

## Passing native checks

| Area | Observed scope |
| --- | --- |
| Control and clients | Public controller setup enrolled tagged devices using private one-use keys, preserved identity on rerun and reboot, and established direct and forced owned DERP TCP. Network policy denied an excluded service, and relay outage prevented fresh forced-relay connections until recovery. |
| Administration and portal | Installed HTTPS proxy and real broker covered reviewed user and personal Auth-ID lifecycles, replay/expiry checks, peer-identity enforcement and deletion that revoked connected access. Static onboarding exposed only the canonical join origin. |
| Unbound and DNS | Public setup, publication, peer-map check, OS-stub queries, DNSSEC over UDP/TCP, updates and reviewed withdrawal passed. Peer/endpoint/role-scoped keys refused other authority and arbitrary shell use. Resolver outage stayed visible without a public fallback. Local records and private configuration survived restart and backup/restore. |
| Recovery | Stopped Headscale restore on a replacement guest preserved keys, client identity and connectivity. Actual native database upgrade with injected startup failure restored matching previous binary/state before a successful repeat. The resolver journal excluded conflicting requests and a lost withdrawal reply was reconciled without replay. |
| Package versions | Headscale 0.29.8 opened the 0.29.7 SQLite database and retained clients with 1.104.7 and 1.106.4. Control socket user management passed. Separate 0.29.8 checks with userspace clients 1.104.7 and 1.106.6 passed same-host direct and forced embedded-DERP pings and retained identities across client restart. ARM64 verification covered package digest and metadata. |

An isolated Debian 13 amd64 fixture ran Headscale 0.29.9 with the managed
configuration and a SQLite database initialized by 0.29.8. Health, Unix-socket
gRPC user and node listing, user creation and deletion, and SQLite integrity
passed. The fixture restored its copied database and reopened it with 0.29.8.
The arm64 check covered the published DEB checksum and metadata.

### Remote agent access

Debian 13 amd64 VMs with Headscale 0.29.9, client 1.106.6 and T3 0.1.18 ran the
[agent access guide](../services/headscale-agent-access.md) with a private CA:

- Fresh hosting without a fixed relay address, relay changes on rerun and client reconnection
- Controller user creation, device approval, expiry and revocation
- `shared` and `personal` access, preserved custom policy and a new tagged enrollment under `personal`
- Tagged enrollment of `agent_vm_lite` and `server_lite`, including recovery from an interrupted run
- Panel sign-in, T3 pairing and WebSocket traffic by MagicDNS name in phone-sized Chromium
- T3 access after an agent VM reboot and while the control server was stopped

A stock Linux client stood in for personal devices.

### One-command hosting and automatic enrollment

The same versions ran the `--headscale-zone` flow on fresh Proxmox VMs. Local
stand-ins replaced Cloudflare's API and address lookup, public DNS and Let's
Encrypt (Pebble). The real Certbot Cloudflare plugin used them.

- One command created the VM, both address records, DNS-validated certificates, the first user and `personal` access
- A refused token, an unprotected token file and a conflicting CNAME stopped setup before a VM existed
- A failed first certificate left Headscale uninstalled, and the same command then completed
- The timer followed a changed public address and refused a private one
- Short-code approval matched the opened sign-in page and refused wrong and used codes
- `check` told apart missing DNS, missing forwarding or NAT loopback, and a working relay
- The server returned after a reboot, and a server with the previous Nginx site gained short-code approval
- `--no-headscale-dns` kept the token while HTTP validation failed and removed it once both certificates had switched
- `patch --tailscale mesh` alone joined an existing agent VM as `tag:agent`, with panel and T3 access from the client and no access back
- An agent VM rebuilt at its old address replaced its saved SSH host keys and earlier device, and kept its MagicDNS name
- Setup refused a new guest at an address that another machine answered

### Care, recovery and the web panel

Debian 13 amd64 VMs with client 1.106.6 and T3 0.1.18 used the same stand-ins,
with headless Chromium for the panels:

- A backup stopped the server for 0.6 seconds and held owner-only files
- `--headscale-upgrade` moved 0.29.8 to 0.29.9 with a device connected, and that device stayed enrolled
- A stalled address update sent one webhook alert after the confirming check, then a recovery notice
- A panel on port 9443 stayed limited to its access sources beside public ports 80 and 443
- The panel refused a wrong code, showed the exact effect for the right one, and added or denied the device
- Panel links and T3 pairing used the LAN address or the MagicDNS name that the browser opened
- A pairing link made on the LAN with **Pair a device with Tailscale** opened T3 from the enrolled client
- The QR code decoded to the exact pairing link
- The client reached the agent VM while the control server did not exist
- A deleted control VM was set up again from the same command after `rm --retired`, and refused to back up its empty network over the saved one
- Restoring onto it reconnected the client and agent VM within 15 seconds without new approvals
- `rm --retired` removed a deleted agent VM's setup, SSH host keys and network device

### Public certificates and the phone app

The same VMs and stand-ins ran the network with `--headscale-certificates`:

- Joining an agent VM installed a certificate for its MagicDNS name before the panel was configured
- The panel, shared site and T3 forward offered it for that name, and the VM's own certificate for LAN addresses
- A client that trusted only the ACME root opened all three by name
- A request with a second name was refused and changed nothing
- With the clock 61 days ahead the server renewed the certificate, and the machine collected and served it
- Collection reported the days left while the control server did not exist
- A rebuilt and restored control server issued the certificate again without the controller, and the machine collected it
- Phone-sized Chromium signed in by name and followed the target of **Open in the T3 Code app on this phone** to T3

### Saved Cloudflare token

The same stand-ins ran hosting with a token from `basaltw credentials cloudflare`:

- Without a saved token and a terminal, setup stopped before a VM existed; a refused token was not saved
- Setup used the saved token without a file, and only the credential store and the server's root-only file held it
- After the token was revoked, a patch stopped before changes and the address update named the replacement command
- The patch command printed after saving a new token replaced the server's copy and corrected both addresses

## Offline and browser boundaries

The integrated backend passed repository CI and the three-VM guide passed
offline walkthrough fixtures. Chromium and Firefox passed 18 Headscale portal
checks with simulated broker responses. Installed HTTPS and actual reviewed
execution have separate native evidence above. See
[portal browser qualification](../agents/browser-testing.md#headscale-portal-and-static-onboarding-boundary).

## Outstanding acceptance

Qualify managed public DNS against Cloudflare, the complete fresh Proxmox
walkthrough with public ACME, router forwarding with a changing address, ARM64
runtime and actually supported native mobile and desktop clients. Machine
certificates need a run against Let's Encrypt, and the pairing link one in the
Android app. Native Firefox ESR, client identity portability, off-host disaster recovery, sequential-minor
upgrades, lost enrollment/logout replies and power loss remain open.

# Headscale network access, relays and DNS

## Access among enrolled systems

New managed networks explicitly permit communication among enrolled nodes.
[Access modes](../services/headscale-management.md#people-devices-and-access)
can limit it to personal devices. Listening addresses and service authentication
still apply. Tailscale accepts overlay traffic ahead of UFW on Linux.
Adopted servers retain their policy. [Enrollment](headscale-enrollment.md)
admits the device to the network trust boundary.

## Owned relays

Managed Headscale enables verified-client embedded DERP and STUN and clears the
upstream public relay map. Direct paths are preferred. When a relay carries
traffic, it sees connection metadata and adds a bandwidth and latency cost.
One relay is a single point of failure for relay-assisted connections. Qualify
client-side logging opt-out and external requests per platform. See [hosting
and network ingress](../services/headscale-hosting.md) and upstream
[embedded DERP configuration](https://headscale.net/stable/ref/derp/).

## MagicDNS and Unbound

Public DNS must resolve the control and join hostnames before enrollment and
through overlay outages. MagicDNS serves overlay node names through the client
resolver. Use a suffix distinct from control hostnames and existing zones.
A Basaltwater saved server name is a local alias.

The [managed resolver](../services/headscale-dns.md) runs on a separate enrolled
Debian node. It serves private UDP/TCP DNS and performs its own recursion and
DNSSEC validation. Verify the node and resolver from another enrolled client
before publishing its address. Explicitly withdraw or replace an advertised
resolver before removing its node. Keep control bootstrap independent and use
the platform's DNS manager; applications with their own DNS settings can
bypass it. External networks retain adopted resolver settings.

The [recovery guide](../services/headscale-recovery.md) covers backups, address
reconciliation and replacement. One resolver is the starting topology;
additional resolvers, LAN publication and split DNS are separate work.

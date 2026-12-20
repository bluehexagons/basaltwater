# Headscale integration

Basaltwater supports independent Debian control-server hosting and client
enrollment, an owned relay, optional Unbound on a separate enrolled node,
a static join page and Web Portal administration. See
[setup and configuration](../services/headscale-setup.md),
[network defaults](headscale-networking.md), and
[enrollment and authority](headscale-enrollment.md).

## Remaining qualification

Use the [Headscale testing catalog](../testing/headscale.md) to select missing
cases for the exact candidate. Prioritize these boundaries:

- Public ACME issuance and renewal, ARM64 installation, and the official
  Windows, macOS, iOS and Android clients. Check pre-join instructions, native
  approval, disconnect/reconnect and access revocation on the actual clients.
- Restrictive access policy, relay and resolver outages, startup before the
  overlay address is ready, and control-host DNS throughout recovery.
- Broader migration, sequential minor-version upgrades and off-host restore.
  Verify working client identities, current revocations, resolver binding and
  independent SSH administration. Exercise interrupted activation and resume.

Additional relay or resolver redundancy, subnet routing, exit nodes, split
DNS, LAN DNS synchronization and [OIDC](headscale-sso.md) remain future scope.

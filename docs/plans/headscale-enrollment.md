# Headscale enrollment and onboarding

See [client setup](../services/headscale-clients.md) and
[portal administration](../services/headscale-portal.md) for current workflows.

- **Instructions:** a static HTTPS join origin provides official client links and
  platform-specific instructions generated from trusted configuration. The QR
  opens only that page. Keep the origin reachable before enrollment from
  the intended network. The page has no keys, private inventory or
  administrative authority. Native control connections use the separate
  control origin directly.
- **Personal devices:** an authorized administrator verifies the person and
  exact pending Auth ID through an authenticated channel and approves the
  native request for that user. Hostname alone is insufficient. Restart native
  registration for a failed or expired request.
- **Managed machines:** after preflight, use single-use, one-hour keys with
  approved tags and private transport. Keep keys out of arguments, logs and
  saved setup. Inspect enrollment before repeating an uncertain join. The
  key's expiry is separate from the enrolled device's lifetime.
- **Authority and recovery:** portal administration uses authenticated,
  authorized native operations through a bounded backend. External endpoint
  discovery and T3 pairing grant no Headscale authority. Preserve SSH
  administration. Offboarding requires revoking the connected node and
  confirming access is gone.

See the [qualification catalog](../testing/headscale.md) for platform and
lifecycle coverage. [OIDC](headscale-sso.md) is deferred.

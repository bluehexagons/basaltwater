---
name: basaltwater-web-gateway
description: Discover, refresh or publish LAN-accessible managed HTTPS sites, supervised previews and loopback forwards.
metadata:
  managed-by: basaltwater
---

# Managed HTTPS gateway

Run `basaltwater-web` as the configured owner. Keep upstreams on loopback,
verify TLS and leave Nginx and firewall policy to setup.

- [Refresh this checkout](references/refresh.md) after edits with `basaltwater-web routes --project . --json`,
  `site status`/`site link`/`site refresh`, `preview restart`, or `forward link`. Preserve URL,
  ports, access, limits, environment and data. Verify a change and leave it running.
- [Copied site](references/static-sites.md) · [Supervised command](references/previews.md)
  · [Forward or client URL](references/forwards.md). Use the Godot skill for game exports.

Verify the exact page on `client_url` before sharing. Report access gaps.
Follow session browser rules. Reviews and local builds grant no publication
authority. New exposure, removal, stopping and production need explicit scope.

---
name: basaltwater-web-gateway
description: Publish, forward or refresh development sites through the managed HTTPS gateway.
metadata:
  managed-by: basaltwater
---

# Managed HTTPS gateway

Check `command -v basaltwater-web` as the configured owner. Keep upstreams
on loopback and TLS verification enabled. Leave Nginx and firewall policy to
managed setup. Use the reference that matches the route.

| Goal | Procedure |
| --- | --- |
| Refresh an authorized development route after edits | [Identify and refresh](references/refresh.md) |
| Copy a build and verify served bytes | [Static sites](references/static-sites.md) |
| Run a supervised project command | [Managed previews](references/previews.md) |
| Give an existing service a separate HTTPS URL | [Live forwards](references/forwards.md) |

For an existing development site, preserve its URL, ports, limits, access,
environment, database and runtime data. Handle the build and refresh, verify
a changed resource or behavior and leave it running. Use the installed Godot
web skill for game exports.

For another device, verify the route's `client_url` with the exact page path
before sharing. Report missing client access or failed verification. Use the
active browser policy for rendered checks.

A read-only review or local build grants no publication scope. Create exposure,
remove a site, stop a route or deploy to production only when requested.

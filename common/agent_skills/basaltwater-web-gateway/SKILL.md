---
name: basaltwater-web-gateway
description: Publish or refresh local development sites through the managed HTTPS gateway.
metadata:
  managed-by: basaltwater
---

# Managed HTTPS gateway

Use only when `command -v basaltwater-web` succeeds. Keep upstreams on loopback
and TLS verification enabled; do not replace missing provisioning with ad hoc
Nginx/firewall changes. Run as the configured owner without sudo.

| Task | Read |
| --- | --- |
| Find or refresh an existing development site | [Refresh](references/refresh.md) |
| Publish or verify a copied site snapshot | [Static sites](references/static-sites.md) |
| Start or restart a supervised live project | [Managed previews](references/previews.md) |
| Provide a separate HTTPS URL for an existing service | [Live forwards](references/forwards.md) |
| Build or publish a Godot export with the `godot` site profile | Installed Godot web skill |

When editing a project with an already authorized local site, handle its needed
build, publication, or restart yourself; do not leave the user a manual restart.
Preserve URL, ports, body limit, environment, database, and runtime data.
Verify a changed resource or behavior: health alone does not prove freshness.
Leave a working development site running.

For a preview link the user can open from their own device, use the HTTPS URL
returned by `basaltwater-web` for the intended live preview, forward, or
published development site. Include the path needed for review. Verify the
changed resource through that route and preserve its access policy. `client_url`
identifies the candidate for handoff. VM loopback URLs work for on-host checks
and supported T3 previews.
See [refresh and verification](references/refresh.md).

Publication and new forwarding require that scope. A read-only review, local
build, or browser check does not authorize exposure or refresh; maintaining a
local site does not authorize production deployment. Stop/remove only when
requested. Use the installed browser skill and session policy for rendered checks.

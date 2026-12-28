# Live forwards

Follow the session browser policy for [T3 preview](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/browser-t3-preview.md#collaborative-preview-and-private-networks).
Use a forward for independent HTTPS access or gateway headers.

## Share a client link

```bash
basaltwater-web preview resolve --port PORT --forward NAME --client --profile godot --path '/app/?view=details#summary' --json
```

Use the loopback **upstream** port. Add `--host ::1` for IPv6. Omit
`--forward NAME` for a unique match and `--profile godot` for ordinary sites.
The resolver probes path and query, retaining the fragment for the browser.

Withhold the link on a loopback redirect (`forward_redirect_local`) or
VM-only policy (`forward_host_only`). Report the gap. Check device routing,
TLS and rendering separately before sharing the verified `client_url`.

For older gateways check `forward list --json` for `host_only` and inspect
the HTTPS path and redirects. `basaltwater-web forward doctor NAME` checks
the exact listener even with a same-name snapshot. If missing, check
`basaltwater-web forward url NAME`. Use `basaltwater-web ca` for CA details.

## Resolve or create

```bash
basaltwater-web preview resolve --route gateway --port PORT --json
```

Read `navigation.url` or the failing `component` and `remediation`.
For `forward_missing`, execute literal `remediation_argv` only when authorized
to expose this service. Resolve again after creation or `forward_conflict`.

For manual creation wait for the private listener. Never forward databases,
SSH, metadata endpoints or another user's service.

```bash
basaltwater-web forward add NAME --listen auto --to 127.0.0.1:PORT --project . --user-unit app.service
basaltwater-web forward link NAME --project . --user-unit app.service --json
```

The gateway selects an HTTPS port, validates Nginx and applies saved source
policy to that listener. Use its printed URL. Keep the upstream private.
Pass `--project` and `--user-unit` (or attach them later with `forward link`,
which updates metadata without touching Nginx or UFW) so `routes --project .`
can find the forwarded service and its backing user systemd unit.
For Godot use `--profile godot`. For documented uploads above 1 MiB set a
bounded `--max-body-size` allowing multipart overhead.

Use `basaltwater-web forward remove NAME` only on request. Owner commands
use the UID-checked control socket without sudo. If unavailable inspect
`systemctl status basaltwater-web-control.service` and arrange saved setup
with the operator. `forward reconcile` is administrator-only.

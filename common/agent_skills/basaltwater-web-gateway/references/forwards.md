# Live forwards

Use T3's [native preview](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/browser-t3-preview.md#collaborative-preview-and-private-networks)
for collaborative work in T3. Resolve a forward when the task calls for an
independently reachable HTTPS URL or gateway-provided headers.

```bash
basaltwater-web preview resolve --route gateway --port PORT --json
```

The read-only resolver returns an existing owned route as `navigation.url`, or
`forward_missing` with a creation `remediation_argv`. Execute those literal
arguments when client-visible access is in scope, then resolve again. If the
creation reports `forward_conflict`, resolve again to pick up the current state.
Failures identify the upstream or gateway in `component`, distinguish transport, timeout,
HTTP and certificate issues, and include `remediation`. Use `--host ::1` for
IPv6 and `--profile godot` when isolation headers are required. VM-side success
does not establish client routing, source-policy access, trust, or rendering.

For a link to share, add `--client` and use the returned `client_url`:

```bash
basaltwater-web preview resolve --port PORT --client --path '/app/?view=details#summary' --json
```

For an existing listener, the resolver checks the path and query on the HTTPS
route and includes the fragment in the link. It withholds `client_url` if the
first response redirects to loopback.
Use `--forward NAME` when several listeners match. A `forward_host_only`
result means saved gateway policy supports only a VM URL for that route.
On older gateways, inspect `forward list --json` for `host_only` and verify the
intended path and any redirect on the gateway-reported HTTPS address.

Create a forward after its loopback service is ready:

```bash
basaltwater-web forward add NAME --listen auto --to 127.0.0.1:PORT
```

Add `--profile godot` for a Godot preview that needs secure-context and
cross-origin isolation headers. If the upstream has a documented request-body
limit above Nginx's 1 MiB default, add a bounded limit such as
`--max-body-size 50m`. The command chooses a permitted HTTPS port, applies the
VM's existing access-source policy, validates Nginx, reconciles UFW, and prints
the URL.

Treat the two ports as distinct: `--to` is the private loopback HTTP upstream;
`--listen` is the externally reachable Nginx HTTPS port. Only the Nginx
listener receives a managed UFW rule. Use the URL printed by `basaltwater-web`
instead of substituting the upstream port or scheme.

Use `basaltwater-web forward list`, `basaltwater-web forward doctor NAME`, and
`basaltwater-web ca` for inspection. The forward doctor tests its exact listener
even when a Godot snapshot has the same name. On an older gateway without that
command, check the HTTPS URL from `basaltwater-web forward url NAME`.
Remove a route when the associated service is no longer intended to be reachable:

```bash
basaltwater-web forward remove NAME
```

Do not proxy databases, SSH, metadata endpoints, or another user's service.
Treat adding or removing a forward as an external exposure change and keep it
within the user's requested scope.

The configured owner runs these commands without `sudo`. The local control
service checks the caller's Unix socket UID against the saved gateway policy;
it cannot accept another user's claimed identity. If a live mutation reports
that the control service is unavailable, check
`systemctl status basaltwater-web-control.service` and ask the operator to rerun
saved VM setup. Do not work around this with a broad sudo grant. The
administrator-only `forward reconcile` command is not available through the
owner-scoped control socket.

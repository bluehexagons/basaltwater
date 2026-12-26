# Service operation and updates

[Documentation index](t3-code.md)

## Service and update model

Basaltwater uses T3 Code's supported per-user background service. Upstream owns
the launcher, immutable version directories, service state, updates, and
rollback. Basaltwater adds a systemd drop-in for the configured workspace,
host, port, PATH, and GitHub CLI environment. The drop-in runs T3's current
upstream `ExecStart` through a small output filter, resolving that command from
the upstream unit on each start so launcher updates do not require a pinned
Basaltwater command. The filter decodes systemd's literal `%%` and `$$` markers
before executing that command, preserving percent signs and dollar signs in
paths and arguments. It removes terminal color codes and hyperlink metadata,
then redacts credential fields, complete authorization/cookie values, and
terminal QR rows from both output streams. It forwards the remaining
diagnostics to T3's normal service log. A pre-start step also sanitizes an
existing `boot-service.log` and its numbered rotations after the previous
service process has stopped.

The user unit is `~/.config/systemd/user/t3code.service`. Basaltwater manages
`~/.config/systemd/user/t3code.service.d/basaltwater.conf`.

User lingering is enabled so the service starts at boot without an interactive
login. Inspect it as the target user:

```bash
systemctl --user status t3code.service
journalctl --user -u t3code.service -n 100 --no-pager
tail -n 100 ~/.t3/userdata/logs/boot-service.log
```

The upstream launcher writes application startup failures, including native
module load errors, to `~/.t3/userdata/logs/boot-service.log`. systemd's journal
primarily records the launcher lifecycle. The managed filter removes startup
tokens, pairing URLs, and their QR image before they reach persistent logs.
On 0.1.13, the upstream background service prints enrollment instructions.
Run `t3 pair` as the service account for manual pairing.
One-time pairing commands intentionally return a fresh URL to the authenticated
caller; do not copy that command output into shared logs or diagnostics.

Stable `0.1.0` splits administrative access into granular permissions and
reserves `review:write` for internal use. Basaltwater's pairing helper validates
the temporary CLI session's complete administrative grant and delegates the
matching permission set, while retaining the older grant for pre-V2 servers.
Incomplete grants are rejected and their temporary session is revoked. This
preserves provider management, settings, previews, filesystem access, and server
updates for newly paired clients. If an existing client reports legacy
permissions after upgrading, enroll it again through the protected pairing
entrypoint. See the
[upstream permission contract](https://github.com/pingdotgg/t3code/blob/v0.1.11/packages/contracts/src/auth.ts).
In 0.1.11 the standard client grant covers existing Connect preferences and
unlinking. On managed Debian, use the host-side workflow for initial linking
and relay configuration. [Connect management](../services/device-pairing.md#t3-connect-management)

The helper sends its temporary administrative bearer only to an explicit
loopback address or `localhost`, with proxies and redirects disabled. Remote
and wildcard server addresses are rejected before a session is issued. The
client-facing base URL remains independently configurable, including IPv6;
it does not determine where the helper sends that bearer.

T3 also records non-fatal provider diagnostics. It can health-check optional
agent CLIs even when setup deliberately omitted them, so a missing-Claude or
similar warning is not a failed configured capability; compare it with the
doctor inventory's `required` fields. T3 polls pull-request status for open Git
repositories as well. An intentional local-only repository with no remote can
therefore log `SourceControlProviderError` with `provider: unknown` while local
Git remains healthy. Do not add a remote or rename a branch solely to silence
that PR-only warning. Repair the remote only when the repository is actually
intended to use a supported hosting provider.

T3's trace and provider-event logs are high-volume. Managed user-cache
maintenance preserves current files while pruning numbered rotations older
than 14 days or beyond a combined 256 MiB. The host doctor inventories the
whole T3 log tree and warns beyond 512 MiB. Use that warning and the maintenance
result to identify pressure; do not manually remove current files from a running
service. A preview wait that intentionally times out can also appear as an
application error in the log and is not, by itself, a readiness failure.

### Restart and reconnect

Service readiness does not exercise the connected desktop client's preview
presentation. With tools that explicitly support desktop automation, one
recognizable stale state returns successful background navigation or DOM results
while `preview_open` produces no visible sidebar or
floating surface, status remains `visible: false`, and snapshots fail. Do not
open replacement tabs or diagnose the application and network from that state.
Restarting only the desktop client may retain the VM-side tab registry. If the
user accepts interruption of all active T3 sessions, run this as the T3 service
account. If another installation owns `t3`, use
`~/.local/bin/basaltwater-t3code-pairing-provider` in its place.

```bash
t3 service restart --base-dir "$HOME/.t3"
```

Reconnect the client and retry one status/open cycle. Prefer managed Playwright
when session policy permits fallback, or continue non-browser checks. Restart the service
before considering a whole-VM reboot so VM-side T3 state is isolated.
Setup queues a final service reload so refreshed provider configuration and
skills take effect, including when runtime and unit versions are unchanged.
It first waits for any upstream update's startup/migration to become ready.
The independent completion worker waits for the setup process to exit and
claims maintenance ownership before restarting T3. It marks the request
`superseded` if another setup has replaced the saved configuration, including
when that setup dropped T3. Setup checks `~/.t3/service.env` before changing
T3 ingress or service settings. If the file overrides the managed `T3CODE_HOST`
or `T3CODE_PORT`, or its contents cannot be checked safely, setup reports the
problem and leaves the file alone. The worker repeats the check before restarting
and records `service_environment_unready` if it fails. Privately reconcile the
file with the intended listener before retrying.

Both the completion worker and any earlier restart required by setup use T3's
native restart for managed standalone T3 0.1.12 or newer stable releases. This
allows the outgoing server to preserve its existing Connect tunnel allocation.
Basaltwater verifies a new systemd invocation after the native restart. Older
runtimes use systemd directly.
[Native restart handoff](https://github.com/pingdotgg/t3code/blob/v0.1.13/apps/server/src/cloud/bootService.ts#L1258-L1279)

In the private completion receipt, `restart.method` identifies `t3_service` or
`systemctl`. `restart.elapsed_seconds` measures the restart command and its
checks. `restart.local_readiness_seconds` measures the time from the verified
restart to stable local HTTP readiness. Check the desktop client to measure
its reconnect time.

After local readiness, the worker checks the host, T3 and all selected
agent tools as the service user. Run `basaltw agent doctor --last-record` to
inspect the redacted `t3_setup` report. The receipt's `agent_readiness`
field is `healthy`, `unhealthy` or `unavailable`. A timeout or recording
failure leaves T3 running and the last report may predate the reload. Check
its timestamp and trigger before relying on it. These checks send no provider
messages.

Internal non-refresh service checks keep a healthy current service. Desktop and
standalone provider lifecycle behavior differs by profile; see the corresponding
setup guide.

T3 Connect can take longer to reconnect than the local service takes to become
ready. An ordinary systemd stop can release a CLI-managed tunnel. On startup,
an environment without a confirmed tunnel waits up to 30 seconds before
contacting the relay, then provisions or registers a tunnel. A preserved tunnel
still needs to reconnect to the relay. Compare the systemd start time with the
first tunnel registration in the service account's
`~/.t3/userdata/logs/relay-client.ndjson` when diagnosing this delay, and confirm
reconnection from the desktop client.
[Tunnel shutdown](https://github.com/pingdotgg/t3code/blob/v0.1.13/apps/server/src/cloud/CloudLink.ts#L1231-L1293),
[tunnel startup](https://github.com/pingdotgg/t3code/blob/v0.1.13/apps/server/src/server.ts#L1292-L1364)

#### Diagnose repeated relay transport stalls

Run `basaltw agent doctor --t3-connect` after Connect recovers. When the
current log covers the latest relay startup, doctor shows the time from
relay launch to first registration, the successful address family and
transport, and the last IPv6 dial error before registration, if any. This interval excludes time
spent waiting for T3 to launch the relay and the client to reconnect.

If IPv6 dials repeatedly fail before successful IPv4 registration, check
the host's IPv6 route even when HTTP/2 is already in use. A `no_route_to_host`
or `network_unreachable` error warrants checking the guest and upstream
network. A `timeout` alone does not identify a routing problem. On an IPv4-only
network, an operator can test `TUNNEL_EDGE_IP_VERSION=4` in the service
account's private `~/.t3/service.env`. Preserve other settings, arrange a
native restart after active work finishes, then compare first registration
times and verify client reconnection. Restore the previous value or remove
the added entry and restart to undo the test.
[Cloudflare edge IP version](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/configure-tunnels/run-parameters/#edge-ip-version)

If `relay-client.ndjson` records QUIC dial timeouts before tunnel registration,
check outbound connectivity to the Cloudflare Tunnel edge. QUIC uses UDP port
7844 and HTTP/2 uses TCP port 7844. A later successful QUIC registration is
evidence of an intermittent failure on that path. Keep raw relay logs private.
[Cloudflare connectivity checks](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/troubleshoot-tunnels/connectivity-prechecks/)

On 0.1.16, check for automatic HTTP/2 fallback first. T3 can switch after
three QUIC outages within five minutes or repeated startup timeouts.
It remembers a successful fallback for up to 24 hours. An explicit
`TUNNEL_TRANSPORT_PROTOCOL` overrides this behavior.
[T3 automatic fallback](https://github.com/pingdotgg/t3code/blob/v0.1.16/apps/server/src/cloud/ManagedEndpointRuntime.ts)

If the host still needs a fixed transport and TCP reachability is verified, set
`TUNNEL_TRANSPORT_PROTOCOL=http2` in the T3 service account's `~/.t3/service.env`.
Keep other entries intact and keep the file private. T3 0.1.13 passes the
setting to its managed tunnel client on the next service start. After an
arranged native restart, check first tunnel registration, `t3 connect status`,
and reconnection from the desktop client. Remove the entry and restart to
restore automatic transport selection.
[T3 transport selection](https://github.com/pingdotgg/t3code/blob/v0.1.13/apps/server/src/cloud/ManagedEndpointRuntime.ts#L253-L269),
[Cloudflare transport setting](https://developers.cloudflare.com/tunnel/reference/run-parameters/#protocol)

#### Sleep inhibition on headless hosts

During full Debian T3 setup, Basaltwater defaults **Keep awake while agents
work** to off in containers and on VMs where logind reports `IdleAction=ignore`.
Physical machines and VMs with other idle actions retain T3's native default.
An unreadable idle action leaves the current configuration alone. Check the
target as the service user.

```bash
busctl --system get-property org.freedesktop.login1 /org/freedesktop/login1 org.freedesktop.login1.Manager IdleAction
t3 policy show
```

Setup validates the unlocked machine default with the selected T3 runtime
before installing `/etc/t3code/policy.json`. It preserves existing administrator
policy and user settings. When the target no longer qualifies or managed T3
is disabled, setup removes only its unchanged policy. Policies take effect
at the next T3 start, normally the final setup reload. See
[T3 managed policy](https://github.com/pingdotgg/t3code/blob/v0.1.16/docs/user/managed-policy.md).

An idle action of `ignore` still allows other sleep triggers. Check desktop
power settings separately. Override the default under **Settings → Maintenance**
if the guest needs to stay awake. Setup leaves logind and inhibitor permissions
alone. Repeated access denials are advisory even when local HTTP and Connect
are healthy. Turning the setting off can leave one last retry during T3's
release grace period. Doctor ignores historical denials after a saved opt-out.
[T3 power settings](https://github.com/pingdotgg/t3code/blob/v0.1.16/docs/user/diagnostics.md#background-activity-and-power)

#### Telemetry

T3 sends usage events to its developers at the **Minimal** level unless you
change it. Events carry hashed IDs, model names and token counts, but no
prompts, responses or file contents. **Full** adds custom model names, which can
reveal a private deployment. Setup leaves the choice to you.

Change it under **Settings → General → Privacy & telemetry**. To lock a server,
add `T3CODE_TELEMETRY_TIER=off` to its private `~/.t3/service.env` and restart
T3 after active work. Administrators can set `"telemetry": false` in the managed
policy instead. Releases before 0.1.18 ignore the saved level and need
`T3CODE_TELEMETRY_ENABLED=false`.

Agent feedback is separate. It is on in 0.1.18 as **When I ask**, and each
report waits for your approval. Turn it off under **Settings → Maintenance**.
[T3 telemetry](https://github.com/pingdotgg/t3code/blob/v0.1.18/docs/user/telemetry.md)

### Runtime updates and recovery

Basaltwater v2 supports fresh installs and existing Orchestrator V2 data.
Managed setup and refresh refuse V1-only, unreadable or ambiguous state before
starting or updating the service. The managed service checks the layout again
at startup, including after boot. Doctor reports a blocked layout and skips
service repair and activation until it is resolved. For a refusal, preserve the
full private data directory and use the [transitional release's recovery guide](https://github.com/bluehexagons/basaltwater/blob/v2.0.0-rc.7/docs/agents/t3-service.md#orchestration-v2-thread-migration).
Retained V1 files can coexist with a valid V2 database.
Setup checks the stable channel and reconciles the same per-user service that
the client updates. Use the [managed update procedure](../../common/agent_skills/basaltwater-t3code/references/updates.md)
to choose between a server-only update and a full setup refresh, check the
launcher, arrange interruption and verify the running version. The following
details explain setup decisions during a failed or interrupted update.

Before handing an existing V2 database to `t3 service install`, Debian setup
runs the stable CLI's read-only database preflight. It uses the exact release
that passed, including when `statev2.sqlite` links to a relocated file.
An incompatible or unreadable database stops T3 setup before service
reconciliation. This applies to reinstalling a missing user unit as well.
Keep the database and use a T3 release that accepts its migration history.
Even `t3 connect status` and `t3 auth session list` can apply migrations while
the server is offline. Verify the running and selected versions before using
these commands. See the [verified baseline](t3-qualification.md#verified-baseline).

During an automatic setup update, an upstream updater failure does not take
down a previously working installation. If the managed service file and active
runtime remain valid, Basaltwater health-checks that runtime, reports that it
was retained instead of updated, and continues setup. A first install,
a damaged runtime, or a failed readiness check remains fatal. Updater failures
include bounded diagnostics from both the beginning and end of npm's output so
an earlier npm error is not hidden by a later successful native-build message.
Even an updater that reports failure may already have started a new service
invocation; setup preserves that migration while validating the retained runtime.
Pending managed configuration changes survive interrupted reconciliation and
are applied on a later setup, without restarting an invocation that already
loaded them.
Setup records this checkpoint in the private
`~/.config/systemd/user/.basaltwater-t3-reconcile.json` file and removes it after
verified application. Its adjacent `.lock` file remains to serialize setup;
rerunning setup completes pending reconciliation automatically.

For older npm-backed runtimes, keep the npm settings scoped to the trusted T3
updater. npm 12 blocks native dependency scripts by default, but inherited `allow-scripts` or
`dangerously-allow-all-scripts` settings cannot be used by T3's nested
project-scoped install: npm rejects that combination with `EALLOWSCRIPTS`.
This also applies when npm reads `allow-scripts` from a user or global
`.npmrc`: the outer `npx` re-exports the setting before T3 starts. Basaltwater
removes only those policy variables inside the `npx` command boundary and
places a managed npm passthrough first in the T3 service PATH. The passthrough
recognizes only an exact versioned `t3` install targeting T3's immutable
`.staging-*` directory. For that call it creates a short-lived, project-scoped
npm policy allowing only `node-pty` and `msgpackr-extract`, then removes the
policy before T3 publishes the runtime. All other npm commands pass through
unchanged, and the target user's normal npm configuration remains unchanged.

If the client reports that its update needs a newer T3 Code service launcher,
rerun the same Basaltwater setup on that VM or follow the focused
[launcher recovery procedure](../../common/agent_skills/basaltwater-t3code/references/updates.md#launcher-recovery).
If it refuses because the running launcher is old, a
[service restart](../../common/agent_skills/basaltwater-t3code/references/updates.md#old-running-launcher)
is usually enough.
The doctor then validates the selected runtime. If npm 12 already
produced an incomplete candidate and T3 rolled back, setup identifies the retained
`failed` or `rolled-back` npm-backed candidate from reviewed service state
and rebuilds its two trusted native dependencies without stopping the active
working version. Then retry **Update server** in the client. A refresh setup
performs the same repair before invoking the upstream updater.
If that retained candidate cannot be probed or repaired, including a command
timeout, setup warns and continues with the upstream updater and active-runtime
checks. An obsolete failed candidate does not block installing the current
release or retaining a healthy service;
failure to validate the selected active runtime still stops setup.
Setup bounds each native probe to 30 seconds and each native rebuild to
10 minutes.

Older npm-backed T3 runtimes need a local `node-pty` build, so Basaltwater also
selects the `gcc` and `g++` provided by `build-essential` for setup-time and
service-initiated updates. This prevents a stale inherited `CC` or `CXX` value
from selecting a missing versioned compiler. Basaltwater validates the native
module, rebuilds an incomplete npm-backed active runtime only after successfully
stopping the service, and waits for several consecutive healthy service and
HTTP 200 checks from the same systemd service invocation before setup succeeds.
A restart resets those checks. Readiness
allows up to 30 minutes, matching the upstream launcher's preparation window:
copying an existing database, migrating it, and optimizing SQLite can take
minutes. Setup prints progress every 30 seconds and fails promptly if systemd
reports a failed service. It does not restart a newly updated runtime a second
time while that runtime may be migrating. This also covers an updater that
restarts a repaired launcher without changing the version. Managed configuration
changes still restart the service when the updater leaves it running unchanged.
A readiness timeout alone does not prove a crash; inspect the boot log before
retrying or interrupting migration. The same active-runtime repair is available
after setup:

```bash
basaltw agent doctor --capability t3code --fix
```

Doctor results establish service readiness only; they do not establish
connected-client presentation, provider sign-in, or remote browser reachability.
Use `--wait-for-t3-startup` after an update to allow the same 30-minute startup
window; it checks for stable readiness without restarting an already active
migration. Ordinary doctor checks remain quick. The web panel hands updates
to T3’s native environment settings. A failed or
timed-out stop skips native repair and leaves readiness unhealthy with the stop
diagnostic.
After updates and reboots, record readiness as the target account with
`basaltw agent doctor --capability t3code --capability host --record`. No
automatic post-boot readiness audit runs.

T3's service-state protocol identifies the launcher and runtime contract, and
upstream has changed that contract as its executable layout evolved. Basaltwater
accepts protocol 2 and later for active runtime selection only when
`activeVersion` is valid SemVer and the installed executable matches a known
layout. This lets a protocol-only launcher update work without assuming that an
unknown runtime layout is executable. Setup, the doctor, and the stable `t3`
wrapper share the version and layout checks. Retained failed-update repair and
cache cleanup can alter or delete runtime data, so they remain limited to
explicitly reviewed protocols 2 through 4 and fail closed for newer protocols.
When upstream changes the active state fields or executable layout, update the
shared state/version/layout definitions and compatibility tests, then review
whether the new protocol is safe for repair and cleanup. Both the standalone
executable layout (`versions/<version>/t3`) and the older npm layout remain
supported. The published runtime archive includes its executable and native
packages. Basaltwater checks its `node-pty` with the executable's embedded Node
using a short-lived preload that exits before T3 opens application state. Host Node.js is not needed
for this check. npm-backed runtimes use the Node configured in the service PATH
and retain the `node-pty`/`msgpackr-extract` repair allowlist. Doctor places that
Node's directory first in the repair PATH so npm and its build scripts use the
same runtime as the service. Host npm must not rebuild a standalone archive
against a different Node runtime. A failed archive probe is reported without
stopping an active service; restore the damaged
version from its matching upstream release archive and rerun setup. Basaltwater
keeps the managed HTTPS route at 50 MiB per request and the pairing route
at its smaller limit. Web and desktop clients allow attachments up to 2 GiB on
the same computer and over direct LAN or Tailscale connections. That allowance
does not raise a reverse proxy's request limit. See the upstream
[attachment limits](https://github.com/pingdotgg/t3code/blob/v0.1.18/docs/user/composer.md),
[background-service documentation](https://github.com/pingdotgg/t3code/blob/main/docs/user/background-service.md),
[update documentation](https://github.com/pingdotgg/t3code/blob/main/docs/user/updating.md),
and [release process](https://github.com/pingdotgg/t3code/blob/main/docs/operations/release.md).

### Legacy T3 service layout

Older Basaltwater installations used a root-owned
`basaltwater-t3code.service` and a separate npm runtime. A subsequent setup
stops that service, starts and validates the upstream user service, and only
then disables and removes the old unit and clears its retained failed state.
A failed legacy stop aborts before updating or activating the replacement.
The old service is restarted if a later migration step fails.

Setup then removes the unused npm runtime in `~/.local/share/basaltwater/t3code`,
which can take about 600 MB. It keeps the folder if a process still runs from it
or if it holds anything setup did not put there.

Retired AppImage files remain user-owned. Check their provenance and current
use before any separately authorized removal.

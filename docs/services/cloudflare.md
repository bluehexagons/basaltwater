# Cloudflare tunnels

`--cloudflare` prepares a web host to use Cloudflare Tunnel as its public edge.
On the first interactive setup run, it walks through authentication, tunnel
creation, and service activation after the deployed Nginx routes are ready.
Prompts appear in the original setup terminal over the same SSH connection;
open the authentication URL in your own browser. `--name` supplies the suggested
tunnel name. Later runs refresh the existing tunnel without prompting.

## Prepare a host

```bash
basaltw setup server_web example.com deploy \
  --cloudflare \
  --deploy example.com https://github.com/example/site.git
```

The setup flow first:

- configures Nginx to trust Cloudflare source ranges and the IPv4/IPv6 loopback
  connection from cloudflared for `CF-Connecting-IP` restoration;
- creates `/etc/cloudflared/README.md`; and
- installs `/usr/local/bin/setup-cloudflare-tunnel`.

Early firewall setup leaves TCP 80 and 443 under the existing origin policy.
A fresh tunnel-only setup adds no direct allowances for those ports. After
`cloudflared` is verified active, setup reconciles the direct web policy and
removes stale Basaltwater web rules. A failed or deferred tunnel activation
retains the existing origin firewall policy, including during a saved rerun.
An active UFW firewall must have a deny or reject incoming default.

Because the Cloudflare edge provides public HTTPS, Nginx serves the tunnel
origin over local HTTP without forcing an HTTP-to-HTTPS redirect. Nginx honors
`X-Forwarded-Proto: https` from cloudflared's loopback connection and uses its
own connection scheme for direct clients. LAN HTTP requests remain HTTP even
if a client sends a forged HTTPS header; backend TLS checks remain effective.
Keep SSH reachable through your management network before enabling the
firewall changes.
Static subpath and directory redirects remain relative so the local HTTP
origin cannot send visitors to a public HTTP URL or an internal port.

Repository deployments skip Let's Encrypt origin certificate requests when
`--cloudflare` is enabled, including when `--ssl` is also present in the setup
configuration. Cloudflare manages the browser-facing certificate; the local
HTTP origin does not need Certbot. This lets initial tunnel activation proceed
before public hostname routing is configured.

## Local testing with a hosts file

A client's hosts-file override affects that client only. Let's Encrypt's
validation servers cannot see it, so it cannot satisfy an HTTP-01 challenge for
a hostname without public DNS. It also does not create a Cloudflare DNS route.
An override pointing directly at the VM bypasses Cloudflare and its edge
certificate: use the local HTTP origin or explicitly trust the generated
self-signed Nginx certificate for local HTTPS testing. After tunnel activation
closes direct web ports, origin tests can use an SSH port forward or the direct
access options below.

## Direct access alongside the tunnel

Use `--cloudflare --lan-access` to keep direct HTTP/HTTPS available from the
target-adjacent private LAN. Debian infers IPv4 `/24` or IPv6 ULA `/64` from the
setup target, unless an explicit static address supplies another prefix. The
controller sends these resolved sources to the target; this does not infer the
controller's LAN as a substitute for a remote target's network.

```bash
basaltw setup server_web 10.23.0.30 deploy --cloudflare --lan-access \
  --deploy site.example.com https://github.com/example/site.git
```

For a specific LAN, VPN, or client, use repeatable `--access-source IP_OR_CIDR`
instead. For unrestricted direct access on TCP 80 and 443, add
`--cloudflare-allow-direct`. This explicit unrestricted option takes precedence
over source restrictions for those two ports. `--no-cloudflare-allow-direct`
returns them to the source-restricted policy, or tunnel-only access when no
sources are configured. Clear saved LAN sources with `--no-lan-access` and
explicit generic sources with `--no-access-source` when removing direct access
through a patch. Include these options in your full setup command, or patch an
already saved host:

```bash
basaltw patch 10.23.0.30 deploy --lan-access
basaltw patch 10.23.0.30 deploy --cloudflare-allow-direct
basaltw patch 10.23.0.30 deploy --no-cloudflare-allow-direct --no-lan-access --no-access-source
```

LAN clients reach Nginx directly alongside the public tunnel. Keep hosts-file
entries pointing the deployed hostnames at the VM, and open their HTTP URLs
for local testing. A bare IP or a `.local` hostname still needs a matching Nginx
route to select the intended site; the firewall option does not create hostname
aliases or a trusted local TLS certificate.

Setup and the tunnel helper save the policy for reruns. The helper can also
change it locally on a host with active UFW. These helper options affect TCP
80 and 443. Manage SSH sources separately through Basaltwater setup.

```bash
sudo setup-cloudflare-tunnel --non-interactive --allow-direct
sudo setup-cloudflare-tunnel --non-interactive --no-allow-direct --access-source 10.23.0.0/24
sudo setup-cloudflare-tunnel --non-interactive --no-allow-direct --clear-access-sources
```

An unchanged ingress and package leave the daemon running during a firewall-only
change. Setup removes stale owned direct-access rules when narrowing sources or
returning to tunnel-only mode. Antistatic and manifest UDP allowances remain independent.
Setup inspects the remaining active UFW rules before reporting success. An
unmanaged web allowance outside the requested sources stops setup with the
conflicting rule.
This includes IPv6 rules, port ranges, and application profiles such as
`Nginx Full`. Review `sudo ufw status numbered` and narrow or remove the rule;
setup preserves unrelated operator rules rather than deleting them silently.

## Create or update a tunnel

The setup run starts the wizard automatically when no tunnel exists. First-time
creation requires terminal input. An unattended run stops before tunnel
activation and retains the existing origin firewall policy. Run the helper on the
host for manual recovery or configuration changes.

```bash
sudo setup-cloudflare-tunnel
```

The helper installs or upgrades `cloudflared` from Cloudflare's signed APT
repository on every run. It authenticates with Cloudflare when creating a
tunnel, writes `/etc/cloudflared/config.yml`, and can install and enable the
`cloudflared` service. After verifying the service is active, it applies the
saved direct-access policy. Tunnel credentials and state are stored under
`/etc/cloudflared` with restrictive permissions.

Setup selects hostnames from deployments completed by the current profile, its
configured signed webhook domain, and its named Gogs and Antistatic services.
Setup with `--build-on` adds the qualified component hostnames from releases
activated by that setup and carries over saved tunnel selections. The tunnel
only includes selected names with enabled Nginx HTTP origins. A local
`refresh` reuses the saved selection. Use the helper to select additional
origins outside the setup, such as manually configured Nginx sites.

```bash
sudo setup-cloudflare-tunnel --non-interactive \
  --hostname api.example.com --hostname downloads.example.com
```

`--hostname` replaces the complete manual selection.
`--clear-hostnames` removes all manually selected names. Setup owns its
separate selection and preserves the manual list on reruns. On a fresh
interactive run without a managed selection, the helper prompts for hostnames.
Each selected name must be a literal DNS hostname on an enabled Nginx HTTP
site for port 80. If a hostname requested by the current setup has no enabled
origin, or if the enabled sites directory cannot be read, the tunnel update
stops before changing ingress or the firewall. Administrative and unrelated
virtual hosts require explicit operator selection. A routine refresh prunes
saved routes whose HTTP origins have been removed from the enabled sites.
Each ingress entry sends its selected hostname to Nginx using Cloudflare's
`httpHostHeader` origin setting. [Cloudflare origin parameters](https://developers.cloudflare.com/tunnel/reference/origin-parameters/#httphostheader)

Older tunnel state contains only the last discovered routes. Rerun the saved
source-built setup to migrate to its configured hostnames, or invoke the helper
with a reviewed `--hostname` list. Do this before a selected-builder conversion.
Review Cloudflare DNS and Access policies for any retired hostname after
migration.

Generated tunnel and Nginx configurations are validated before activation. A
non-interactive refresh compares complete hostname/origin entries, repairs a
missing or invalid config, and verifies that the service is active; it reports
failure when the service cannot be started instead of claiming success.
Changed ingress restarts cloudflared before recording the routes as applied;
failed restarts leave the prior route state and a `pending_activation` flag so
the next refresh retries even when only repairing an unchanged route set.
An unchanged, valid configuration leaves the running daemon alone when it is
already using the installed executable.
Interactive updates reuse the installed service. A restart briefly interrupts
existing tunnel connections; use replicas if uninterrupted edge access is needed.
New installations keep the connection established by `cloudflared service
install` instead of immediately restarting it. Refreshes also install a missing
service, so a saved tunnel can recover from an interrupted service installation
without another login or tunnel creation.

Setup installs `/etc/systemd/system/cloudflared.service.d/50-basaltwater-startup.conf`
with a finite 120-second startup allowance for DNS retries and automatic
QUIC/HTTP2 transport fallback. It retains the service's readiness notification;
a process that has not connected cannot pass activation merely by running.
Service commands have bounded waits. Startup failures print the cloudflared
version, selected systemd properties, and the last 40 journal entries, omitting
settings and redacting inline authentication secrets. Pending routes stay
unapplied and setup leaves the firewall unchanged until activation succeeds.

Rerun setup to apply changes to its managed hostname selection. Use the helper's
`--hostname` list to publish additional sites. Routine refresh keeps the saved
selection, including when another Nginx virtual host appears.

Verify the service and generated routes:

```bash
sudo systemctl status cloudflared
sudo journalctl -u cloudflared -n 100 --no-pager
sudo systemctl show cloudflared -p Type -p TimeoutStartUSec -p Result -p ExecMainStatus
sudo cloudflared tunnel --config /etc/cloudflared/config.yml ingress validate
```

A service startup timeout does not identify the connection failure by itself.
Inspect the journal for DNS resolution, transport timeouts, or credential
errors. The VM needs working DNS for Cloudflare's tunnel endpoints and outbound
port 7844: UDP for QUIC or TCP for HTTP/2. The default automatic protocol can
fall back when one transport is blocked; neither can connect if both are
blocked. Check host and provider/network firewalls using
[Cloudflare's connectivity guide](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/troubleshoot-tunnels/connectivity-prechecks/).
Client hosts-file overrides for site domains do not replace this outbound
connection and do not cause the daemon to become ready.

Point each hostname at the tunnel in Cloudflare DNS/Zero Trust with a proxied
CNAME targeting `<TUNNEL_UUID>.cfargotunnel.com`. The helper manages local
ingress and the daemon; it does not create or replace public DNS records.
Missing hostname records or records pointing at an old tunnel still need to be
configured in the Cloudflare account. The generated ingress uses
`http://localhost:80`; keep the catch-all `http_status:404` rule last. See the
generated `/etc/cloudflared/README.md` for manual configuration steps and
[Cloudflare's DNS instructions](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/routing-to-tunnel/dns/).

## Require post-quantum tunnel transport

On a managed tunnel host with working outbound UDP port 7844, require hybrid
post-quantum key exchange for the connector's QUIC connections to Cloudflare:

```bash
sudo setup-cloudflare-tunnel --non-interactive --post-quantum
```

The helper writes `protocol: quic` and `post-quantum: true`, restarts the
connector, and checks service readiness. Its systemd drop-in clears the
transport and token environment overrides in strict mode. Setup verifies that
the loaded service uses Cloudflare's locally managed command with
`/etc/cloudflared/config.yml` and `Type=notify`. It also checks the running
process so a daemon launched under older settings cannot pass verification.
Modified units that bypass these settings need to be reconciled before setup
can proceed.

Strict mode disables classical key exchange and HTTP/2 fallback on this
connection. Setup and refresh preserve the selection. If activation fails,
they retain the selected transport for retry and defer origin firewall
changes. Check the cloudflared journal and UDP reachability, or restore the
automatic transport policy:

```bash
sudo setup-cloudflare-tunnel --non-interactive --no-post-quantum
```

The setting covers the connector-to-edge connection. Check each replica if
the tunnel uses multiple connectors.
Verify the [browser-facing TLS key exchange](client-ca-trust.md#check-hybrid-tls-key-exchange)
separately. [Cloudflare tunnel run parameters](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/configure-tunnels/run-parameters/#post-quantum)

## Verify public routes after setup

Choose a static entry page or the application's documented service health path.
On the web target, check the Nginx response for the intended hostname, then
check which rule in the generated tunnel configuration matches the same URL:

```bash
curl --silent --show-error --max-time 15 --output /dev/null \
  --write-out '%{http_code}\n' --header 'Host: beta.example.com' \
  http://127.0.0.1/health.html
sudo cloudflared tunnel --config /etc/cloudflared/config.yml ingress rule \
  https://beta.example.com/health.html
```

The example expects HTTP 200 from Nginx and a hostname rule pointing to
`http://localhost:80`. If Nginx returns HTTP 200 and the tunnel selects
`service: http_status:404`, the generated ingress has no matching hostname.
For a hostname declared by Basaltwater, include it in the deployment or
service configuration and rerun the setup command that manages it. If the
hostname rule matches and public HTTPS still fails, check the Cloudflare DNS
record for the intended tunnel and the running `cloudflared` service.
[Cloudflare ingress matching](https://developers.cloudflare.com/tunnel/features/locally-managed-tunnels/configuration-file/)

From a client using public DNS, check the HTTPS response with TLS verification:

```bash
curl --silent --show-error --max-time 15 --output /dev/null \
  --write-out '%{http_code}\n' https://beta.example.com/health.html
```

During a rerun or conversion, check every selected hostname and any published
subpath shared with another application. Use one known page or health path per
route, including retained routes. Verify application behavior separately when
the HTTP status alone cannot establish it.

## Finish the public hostnames

Basaltwater does not change these zone settings. Check them once for each
domain, including one that moves from another host:

- Turn on **Always Use HTTPS** under **SSL/TLS > Edge Certificates**. The tunnel
  origin serves HTTP without redirecting it, so pages otherwise also load
  unencrypted at `http://` addresses.
- Keep a proxied `www` record and add a **Redirect Rule** from `https://www.*` to
  `https://${1}` with status 301 and the query string preserved. `www` then needs
  no `--deploy` entry. A `522` there means that the record points to an unreachable
  origin and no rule matched. For a new record use the placeholder address
  `192.0.2.1`. [Cloudflare's example](https://developers.cloudflare.com/rules/url-forwarding/examples/redirect-www-to-root/)
- Set **Browser Cache TTL** to **Respect Existing Headers** under **Caching >
  Configuration**. Another value also applies to pages and missing files.

Each of these addresses should answer with a redirect to HTTPS, and `www` should
end at the main domain:

```bash
for url in http://example.com/ http://www.example.com/ https://www.example.com/; do
  curl --silent --location --max-time 15 --output /dev/null \
    --write-out "%{http_code} %{num_redirects} %{url_effective}\n" "$url"
done
```

## Cache fingerprinted deployment assets

Basaltwater's [static deployment cache policy](deployments-manifests.md#addresses-caching-and-headers)
gives public, fingerprinted JavaScript, CSS, and images a long lifetime at the
origin while HTML and fixed filenames revalidate. Cloudflare recognizes these
common asset extensions by default. Keep **Browser Cache TTL** set to
**Respect Existing Headers** and leave Edge TTL on the origin policy.

If a zone already uses rules that override the default, scope the asset rule
to the application's hostname and fingerprinted asset directory. For example,
a deployment mounted at `/guide/` can use:

```text
http.host eq "www.example.com" and starts_with(http.request.uri.path, "/guide/_immutable/")
```

Set the matching assets to **Eligible for cache** and use the origin's cache
headers. Preserve the existing policy for the rest of the zone, including HTML
and service-worker updates. For a deployment at the domain root, use
`/_immutable/` in the expression. See [Cloudflare cache rules](https://developers.cloudflare.com/cache/how-to/cache-rules/settings/)
and [default cache behavior](https://developers.cloudflare.com/cache/concepts/default-cache-behavior/).

After deployment, [check the public pages](../reference/cli-project-workflows.md#prepare-and-check-a-manifest):

```bash
basaltw manifest check-site https://www.example.com/ https://www.example.com/guide/
```

It reports fingerprinted files that are still checked on every visit, pages or fixed
names that browsers may keep, files missing from Cloudflare's cache after a second
request, and missing files that do not return 404. Check a service worker separately,
since pages register it from a script.

## Package updates

Every setup, patch, or helper run that refreshes a saved tunnel also refreshes
Cloudflare's signing key and stable APT source, refreshes package indexes, and
installs the current APT candidate. This migrates older standalone `.deb`
installations that lacked a repository. An installed `cloudflared` command no
longer skips the package check. Index download or signature failures stop setup
instead of accepting stale indexes as a successful update.
This package check runs even when general setup skips its already-completed
system package upgrade; `--refresh-packages` is not required for tunnel updates.

On security-enabled hosts, `auto-update-apt.timer` also upgrades packages from
this repository daily at 06:00, with the normal randomized delay. Cloudflare's
[package installations require package-manager updates](https://developers.cloudflare.com/tunnel/guides/update-cloudflared/);
the client's built-in updater does not maintain these installations.

Both tunnel setup and successful scheduled APT upgrades compare the running
service's executable with `/usr/bin/cloudflared`. A daemon still using the old
executable is restarted and checked for activation, even when ingress is
unchanged. A current daemon is left running. Scheduled updates leave an
inactive or missing service alone. A failed restart fails the maintenance job
and uses its normal failure notification. Later runs retry an older executable
that is still running, even without another package upgrade. If a failed
restart leaves the service inactive, inspect its journal and start it again
with `sudo systemctl start cloudflared`. A service configured to run another
executable must have its `ExecStart` path corrected before activation can pass.

Updating the controller checkout alone does not update a server. Rerun its
saved setup or patch to stage the current helper and scheduled updater:

```bash
basaltw patch server.example deploy --cloudflare
```

Then inspect package availability, the daemon's startup version, and the timer:

```bash
cloudflared --version
apt-cache policy cloudflared
sudo journalctl -u cloudflared -n 100 --no-pager
sudo systemctl status auto-update-apt.timer
sudo journalctl -u auto-update-apt.service -n 100 --no-pager
```

`cloudflared --version` reports the executable on disk; an older startup
version in the current daemon's journal can indicate that it still needs a
restart. Package activation briefly interrupts existing tunnel connections.

## Webhooks and direct services

### Large uploads

The Cloudflare edge has its own
[upload limits](https://developers.cloudflare.com/cache/concepts/default-cache-behavior/#upload-limits),
separate from the application's and Nginx's body limits. Free and Pro zones allow
100 MB, and the zone's Maximum Upload Size can be lower. A local `129m` gateway
limit therefore does not make a 128 MiB backup upload fit through Cloudflare.
Check the zone policy before qualifying backup restores or large Git LFS uploads.
Use an already authorized direct LAN/VPN HTTPS endpoint for larger local uploads,
keeping the intended hostname and certificate verification, or use an upload
workflow that splits requests into smaller parts. DNS-only records are not a
tunnel route and do not provide the Cloudflare edge certificate.

### Webhooks

For signed build webhooks, use `--webhook-builds --webhook-domain DOMAIN`
with `--cloudflare`. The shared tunnel setup selects the configured webhook domain
and activates the HTTP origin. First-time
account authentication and public DNS configuration remain required.
See [webhook configuration](webhook-builds.md).

### Direct UDP services

The public hostname routes generated here do not proxy UDP. An Antistatic
deployment therefore keeps its direct UDP 3478 STUN access (and any required
direct TCP service port) even when `--cloudflare` is enabled; the public IP must
remain reachable for those ports. Use TCP ports other than 80 or 443 for hostless
Antistatic services on a Cloudflare origin. [Antistatic services](./antistatic.md)
Repository services can declare `public_udp` listeners in their manifest;
setup opens those UFW rules before tunnel activation and retains them when
closing public HTTP/HTTPS. Their optional hostnames describe DNS-only A/AAAA
records pointing directly at the public server IP; they are not tunnel ingress
routes. Provider firewall rules and DNS records still need configuration.

## Limitations and recovery

- `--cloudflare` changes Nginx behavior during setup and reconciles the origin
  firewall policy after the tunnel becomes active. The tunnel helper preserves
  existing SSH rules and UFW defaults. Use `--ssh-access-source` in setup to
  add a management network independently of direct web access.
- Tunnel creation requires an interactive browser login and Cloudflare account
  access; unattended setup cannot create the initial tunnel.
- If initial tunnel creation stalls or a previously verified tunnel becomes
  unavailable, inspect `cloudflared` and Nginx journals. An SSH port forward
  can reach the local origin for testing.
- To stop using the tunnel, restore the desired 80/443 firewall policy and
  remove or disable the Cloudflare-specific Nginx config after validating the
  replacement configuration.

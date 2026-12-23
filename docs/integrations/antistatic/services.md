# Antistatic services

Basaltwater can deploy the Antistatic lobby server and antistatic-db on a
Debian web or lightweight server. Services run under systemd and can be
published through Nginx or directly on a host port.

## Lobby server behind Nginx and SSL

```bash
basaltw setup server_lite 192.168.1.10 \
  --antistatic-server lobby.example.com \
  --ssl --ssl-email admin@example.com
```

The release is downloaded from the official
`bluehexagons/antistatic-server` GitHub releases. Reports use bounded JSONL
storage under `/var/lib/antistatic`. The service has health checks and automatic
restart behavior.

Setup requires a SHA-256 digest in the GitHub release metadata for the selected
architecture. It verifies the staged bytes before replacing the executable and
rechecks the installed bytes when reusing a tag. A matching legacy tag-only
record gains a digest on the next setup. If a tag's recorded digest or its
installed bytes differ, setup stops. Compare the release and local binary with
a trusted copy and investigate the discrepancy before attempting recovery.

Release metadata is retained under `/opt/basaltwater/state/antistatic_release.json`
and `antistatic_db_release.json`. Missing files allow a fresh installation;
malformed or empty records, invalid tags, symlinks, special files, or files over
1 MiB stop release installation. Restore a verified backup or explicitly
quarantine invalid metadata after reviewing the installed version. Downloads
are staged beside the destination binary and published by atomic rename.
The shared release-state read safeguards also apply to Godot, Butler, and Gogs.

Use `--cloudflare` when the hostname is published through a Cloudflare tunnel:

```bash
basaltw setup server_web 192.168.1.10 \
  --antistatic-server lobby.example.com \
  --cloudflare
```

Admin access requires a hostname and either `--ssl` or `--cloudflare`.
Plaintext admin requests are rejected.

## Custom internal port

For multiple client release lines, deploy repository manifests with repeated
`--deploy DOMAIN 'URL#branch=NAME'` options; see [Deployments](../../services/deployments.md).
Each domain receives its own service account, persistent data, and automatic
HTTP port. The built-in `--antistatic-server` option installs one latest-release
service and does not select a maintenance branch.

Only one process can serve STUN on port 3478; the others share that responder
with `-stun-port 0`. In the manifest, pass `-stun-port {{udp_3478}}` and declare
`"public_udp": [{"port": 3478, "hostname": "stun.example.com"}]`. Then add
`&public-udp=off` to the source of every deployment except the STUN owner; see
[several deployments of one server](../../services/deployments.md#several-deployments-of-one-server).
Setup opens the UFW rule automatically. Also allow 3478/udp
in the provider firewall and point the DNS-only STUN hostname at the server's
public IP. Cloudflare tunnels carry the HTTP services separately.

The default internal port is 8080. Specify another port after the hostname:

```bash
basaltw setup server_web 192.168.1.10 \
  --antistatic-server lobby.example.com:9090 \
  --ssl --ssl-email admin@example.com
```

## Hostless direct mode

Use `:PORT` to listen directly without an Nginx virtual host:

```bash
basaltw setup server_lite 192.168.1.10 \
  --antistatic-server :8080
```

If UFW is active, setup opens the selected direct TCP port. HTTP tunnel
providers do not proxy UDP; the built-in STUN responder remains directly
reachable on UDP 3478.

## Report administration

Store the admin password interactively, then reference the username:

```bash
basaltw credentials set antistatic-admin --service antistatic --destination 192.168.1.10
basaltw setup server_lite 192.168.1.10 \
  --antistatic-server lobby.example.com \
  --antistatic-admin antistatic-admin \
  --ssl --ssl-email admin@example.com
```

Disable the interface and remove its remote credential with:

```bash
basaltw setup server_lite 192.168.1.10 \
  --antistatic-server lobby.example.com \
  --no-antistatic-admin \
  --ssl --ssl-email admin@example.com
```

The credential is stored in the mode-0600 workspace store and installed in a
root-only environment file. Nginx limits `/admin` traffic to ten requests per
minute per client with a small burst. It conditionally records only failed
Basic Auth attempts, without the Authorization header; five failures within
ten minutes trigger a one-hour Fail2ban source ban. Check the active jail with
`sudo fail2ban-client status basaltwater-antistatic`.

### Report administration for repository deployments

For a server installed with `--deploy`, use the exact deployment domain in
both the credential and setup commands. A repeated flag configures a second
deployment on the same target. The saved setup must use `--ssl` or
`--cloudflare`.

```bash
basaltw credentials set operator --service antistatic-deploy --destination beta.example.com
basaltw patch web.example.com deploy --deploy-antistatic-admin beta.example.com operator
```

The first command prompts for the password. Setup saves the domain and username
and delivers the password through the private target setup payload. It applies
the root-only environment file after deploying releases, including selected
builder releases. The flag expects the standard Antistatic `server` component
with a trusted loopback proxy. Applying a credential change restarts that
instance and clears its in-memory matchmaking state. Verify that `/health`
responds and open `/admin/` over HTTPS.

Use the same commands to rotate a password. To clear credentials managed by
setup, run `basaltw patch web.example.com deploy --deploy-antistatic-admin beta.example.com ''`.

## antistatic-db

Deploy the database service behind Nginx:

```bash
basaltw setup server_web 192.168.1.10 \
  --antistatic-db db.example.com \
  --ssl --ssl-email admin@example.com
```

Use `:8081` for direct hostless mode:

```bash
basaltw setup server_lite 192.168.1.10 \
  --antistatic-db :8081
```

## Related policy

Both services select the newest stable release with an asset for the target
architecture. See
[Recurring maintenance](../../operations/maintenance.md) and the [Command-line reference](../../reference/command-line.md).

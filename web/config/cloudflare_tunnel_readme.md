# Cloudflare Tunnel setup

When a host is configured with `--cloudflare`, basaltwater installs
`setup-cloudflare-tunnel` and prepares the Nginx origin for Cloudflare Tunnel.
The first interactive setup run starts the wizard in the original setup
terminal after deploying the sites. Open the authentication URL in your browser;
the configuration's friendly name is suggested as the tunnel name. Subsequent
setup runs refresh the saved tunnel automatically.

## Automated setup

For recovery or manual changes, run the helper on the configured host:

```bash
sudo setup-cloudflare-tunnel
```

It installs or upgrades `cloudflared` from Cloudflare's signed APT repository
on every run, authenticates with Cloudflare when creating a tunnel, creates
or reuses a tunnel, writes the tunnel configuration, and can install and enable
the systemd service. Early setup preserves the existing TCP 80/443 policy and
adds no origin allowances. The helper applies a new direct web policy after
verifying that the service is active. Setup's `--lan-access` / `--access-source`
retain direct access from their networks; `--cloudflare-allow-direct` allows
unrestricted direct HTTP/HTTPS alongside the tunnel.
The helper requires active UFW and preserves the existing SSH rules and defaults.

For local changes after setup, run one of:

```bash
sudo setup-cloudflare-tunnel --non-interactive --allow-direct
sudo setup-cloudflare-tunnel --non-interactive --no-allow-direct --access-source 192.168.0.0/24
sudo setup-cloudflare-tunnel --non-interactive --no-allow-direct --clear-access-sources
```

Omitting these options preserves the saved policy. LAN clients can use hosts-file
entries mapping deployed hostnames to the VM and browse their HTTP URLs. This
is direct origin access alongside the tunnel; a bare IP URL does not select a
particular hostname-based Nginx site.

Setup selects the deployed sites and named webhook, Gogs, and Antistatic origins
configured for Cloudflare. Setup with `--build-on` adds the qualified hostnames of
the releases it activates and carries over saved selections with enabled Nginx
HTTP origins. Rerun the original setup to publish a new managed hostname.
For another enabled Nginx HTTP origin, set the complete manual list with
repeatable `--hostname` flags:

```bash
sudo setup-cloudflare-tunnel --non-interactive --hostname api.example.com
```

The helper stores the hostname selection and credentials under
`/etc/cloudflared`. Subsequent refreshes use that selection. Use
`--clear-hostnames` to withdraw all manual names. Before converting a
source-built target with legacy Nginx-discovered tunnel state, rerun its
source-built setup or supply a reviewed `--hostname` list.

Each refresh also repairs Cloudflare's signing key and APT source so older
standalone package installations can receive updates. On security-enabled
hosts, `auto-update-apt.timer` checks all configured repositories daily at
06:00 with a randomized delay. Setup and scheduled APT updates restart an
active daemon if it is still using a replaced executable, then verify that it
loaded the installed package. An unchanged package and ingress do not require
a restart. A restart briefly interrupts existing tunnel connections.

Check package availability and scheduled update failures with:

```bash
cloudflared --version
apt-cache policy cloudflared
sudo systemctl status auto-update-apt.timer
sudo journalctl -u auto-update-apt.service -n 100 --no-pager
```

## Manual setup

Use these steps for an independently managed tunnel. Apply changes to a
Basaltwater-managed tunnel through its setup command or helper.

1. Install `cloudflared` using the [Cloudflare installation guide](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/).
2. Authenticate and create a tunnel as your regular user:

   ```bash
   cloudflared tunnel login
   cloudflared tunnel create basaltwater
   ```

3. Set `TUNNEL_ID` to the ID printed by `cloudflared tunnel create`. Install
   the credentials file for the system service with root-only permissions, then
   write `/etc/cloudflared/config.yml`:

   ```bash
   TUNNEL_ID="replace-with-the-id-from-cloudflared"
   sudo install -d -o root -g root -m 0750 /etc/cloudflared
   sudo install -o root -g root -m 0600 \
     "$HOME/.cloudflared/${TUNNEL_ID}.json" \
     "/etc/cloudflared/${TUNNEL_ID}.json"

   sudo tee /etc/cloudflared/config.yml >/dev/null <<EOF
   tunnel: ${TUNNEL_ID}
   credentials-file: /etc/cloudflared/${TUNNEL_ID}.json

   ingress:
     - hostname: example.com
       service: http://localhost:80
     - hostname: api.example.com
       service: http://localhost:80
     - service: http_status:404
   EOF
   sudo chmod 0600 /etc/cloudflared/config.yml
   ```

4. Install and start the service:

   ```bash
   sudo cloudflared --config /etc/cloudflared/config.yml service install
   sudo systemctl enable --now cloudflared
   ```

Keep the `http_status:404` rule last. Add DNS records for each hostname in
Cloudflare Zero Trust/DNS and point them at the tunnel.

## Origin behavior

With `--cloudflare`, generated Nginx sites serve the tunnel origin over local
HTTP instead of redirecting it to HTTPS. Applications still receive
`X-Forwarded-Proto: https`, so they generate secure public URLs correctly.

Verify the tunnel and generated routes with:

```bash
sudo systemctl status cloudflared --no-pager
sudo journalctl -u cloudflared -n 100 --no-pager
sudo cloudflared tunnel --config /etc/cloudflared/config.yml ingress rule \
  https://example.com/health.html
```

Follow the [public route checks](https://github.com/bluehexagons/basaltwater/blob/main/docs/services/cloudflare.md#verify-public-routes-after-setup)
to compare tunnel rule selection with the Nginx origin and public HTTPS responses.

Cloudflare Tunnel does not proxy UDP. Services such as Antistatic STUN still
need their direct public UDP port and any required direct TCP port.
Manifest service components can declare these through `public_udp`; setup
opens the host UFW rules and retains them when closing web ports. Optional UDP
hostnames must use DNS-only A/AAAA records for the server's public IP, with the
same UDP allowance in any provider firewall.

# Cloudflare Tunnel setup

Basaltwater installs `setup-cloudflare-tunnel` on hosts configured with
`--cloudflare`. First-time setup opens the interactive wizard. Later setup
runs refresh the saved tunnel. For manual recovery on the configured host:

```bash
sudo setup-cloudflare-tunnel
```

The helper installs `cloudflared` from Cloudflare's signed APT repository,
updates ingress under `/etc/cloudflared` and activates the service. It keeps
the existing TCP 80/443 policy until it confirms the tunnel is active. Use
saved Basaltwater setup to manage its selected hostnames and access sources.
Use the helper's `--hostname` options for a complete manual selection of
additional enabled Nginx HTTP sites. Use `--clear-hostnames` to remove the
manual selection.

Follow the [managed tunnel guide](https://github.com/bluehexagons/basaltwater/blob/main/docs/services/cloudflare.md)
for direct-access policy, DNS, updates and recovery.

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

For services requiring public UDP, declare and verify direct access separately.
[Webhooks and direct services](https://github.com/bluehexagons/basaltwater/blob/main/docs/services/cloudflare.md#webhooks-and-direct-services)

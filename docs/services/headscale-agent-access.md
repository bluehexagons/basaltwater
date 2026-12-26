# Reach agent VMs from a phone or laptop

Run one small Headscale VM at home, join each agent VM, then open T3 Code from
your own devices at an address such as `https://agent-1.mesh.example.com`. The
controller runs every command over root SSH. This route needs no DNS VM.

All names and addresses are fictional. Replace them with your own.

## Before you start

- Forward TCP 443 and UDP 3478 to the control VM's LAN address. Do not forward
  SSH or T3. Add TCP 80 when Cloudflare does not host your zone's DNS.
- An ISP that shares one public address between customers (CGNAT) cannot forward
  ports. Host the control server on a small public VPS instead.
- When Cloudflare hosts your zone's DNS, save a token for it on the controller:

```bash
basaltw credentials cloudflare example.com
```

This opens Cloudflare in your browser with the DNS permission filled in. Sign in,
limit the token to your zone, create it and paste it into the hidden prompt once.
Every later setup uses the [saved token](../agents/credentials.md#cloudflare-dns-token).

The control VM keeps its own copy in a root-only file. The token can change every
record in the zone, so use a zone without unrelated production services if you can.

## Create the control server

This uses a [registered Proxmox node](../operations/proxmox.md) named `pve1`.

```bash
basaltw setup server_lite 192.0.2.10/24 agent \
  --provision-on pve1 --name mesh-control --hostname mesh-control \
  --memory 2G --cores 2 --storage root local-lvm 16G \
  --gateway 192.0.2.1 --dns 192.0.2.1 \
  --ssh-access-source 192.0.2.0/24 \
  --headscale-zone example.com --headscale-certificates \
  --headscale-user alice --headscale-access personal \
  --ssl-email operator@example.com
```

`--headscale-zone` uses `vpn.example.com` for the server, `join.example.com` for
the device instructions and `mesh.example.com` for enrolled systems, and saves
the network as `mesh`. Options such as `--headscale-domain` change one name.

`--headscale-certificates` gives each agent VM a certificate that browsers and the
T3 app already trust. Names such as `agent-1.mesh.example.com` then appear in public
certificate logs; the addresses stay private. To keep the names private too, use
`--headscale-dns` instead and [install each VM's certificate
authority](client-ca-trust.md) on your devices.

With either option, Basaltwater creates both public records with the saved token,
checks your Internet address every five minutes and proves the names to Let's
Encrypt through DNS. Without both, point the names at your address yourself and keep
them current.

`--headscale-user` and `--headscale-access personal` run once: they create your
user and let only personal devices start connections.

Setup ends by checking the names and relay from the controller. Repeat it after
router changes:

```bash
basaltw headscale-manage check mesh
```

If a name works only on the server itself, your router lacks NAT loopback.
Resolve both names to `192.0.2.10` in the router's DNS. Do not use `/etc/hosts`:
cloud-init rewrites it on Proxmox guests at every boot.

## Join the agent VMs

An existing VM with T3 Code needs one command:

```bash
basaltw patch 192.0.2.21 agent --tailscale mesh \
  --web-panel --ssl --web-panel-password --lan-access
```

Leave out the second line when the VM already has the HTTPS panel. Add
`--tailscale mesh` to `basaltw setup agent_vm` or `agent_vm_lite` for a new VM.

The saved network authorizes enrollment, and agent VMs join as `tag:agent`.
`--lan-access` limits other access to the VM's LAN. Joined machines always accept
their tailnet too, because Tailscale admits enrolled devices ahead of UFW.

Join one VM at a time. Setup prints its address as **Web panel over Tailscale** and
says when that address has no certificate to install.

## Add a phone or laptop to the network

1. On the device, open `https://join.example.com`, install Tailscale and select
   your server.
2. Sign in. The page shows a command that contains an Auth ID.
3. On the controller, run `basaltw headscale-manage approve mesh` and type the
   last six characters of that Auth ID.
4. Open `https://agent-1.mesh.example.com`. The panel's sign-in appears without a
   certificate warning.

On Android, the server setting is under **Settings → Accounts → ⋮ → Use an
alternate server** in the Tailscale app. Keep **Settings → DNS settings → Use
Tailscale DNS** on, or the names do not resolve.

## Pair T3 Code

Repeat this for each agent VM. A pairing link works once, until the time shown with it.

- **Browser:** sign in to the panel, open **T3 Code → Pair a device** and choose
  **Pair this browser**.
- **Android or iOS app, with a computer nearby:** open that page on the computer and
  choose **Pair another device**, or **Pair a device with Tailscale** when you opened
  the panel at its LAN address. In the app, choose **Settings → Environments → Add
  environment → Scan QR code**.
- **Phone alone:** open the panel in the phone's browser, choose **Pair another
  device**, then **Open in the T3 Code app on this phone** and confirm there. You can
  also paste the link into the app's **Address** field.

Links for the LAN address, including those from `basaltw agent web pair`, stop
working away from home. Turn off Wi-Fi and open T3 again to test from outside.

The app reaches your VMs only while Tailscale is connected. Notifications while the
app is closed come through [T3 Connect](device-pairing.md#t3-connect-management),
which is separate and optional.

## Operate it

```bash
basaltw headscale-manage nodes-list mesh
basaltw headscale-manage expire mesh --id 7   # require a new approval
basaltw headscale-manage revoke mesh --id 7   # remove a lost device
```

Revoking a device ends its network access. Revoke its T3 session separately.

- Basaltwater manages VMs at their saved LAN addresses. The control server is not
  on its own tailnet, so run `headscale-manage` from the LAN.
- Existing connections can continue while the control server is offline. New
  devices and relayed connections need it.
- To approve devices and see the server's state in a browser at home, add a
  [panel to the control server](headscale-portal.md#open-it-on-a-control-server).
- Setup keeps [backups](headscale-recovery.md#back-up-and-restore-from-the-controller)
  on the controller. Run `basaltw headscale-manage backup mesh` after approving a
  phone or laptop. The same page shows how to replace a lost control VM.
- The control server [checks itself](headscale-hosting.md#server-checks-and-alerts)
  every 15 minutes. Add `--notify` to its setup or a patch to be told when a
  certificate, the relay or an address update fails.
- To add [public certificates](headscale-hosting.md#public-certificates-for-machines)
  to an existing network, patch the control server with `--headscale-certificates`,
  then repeat the patch on each agent VM.
- When setup reports an earlier Headscale version, patch the control server with
  `--headscale-upgrade`.
- To replace the DNS token, run `basaltw credentials cloudflare example.com` again,
  then `basaltw patch 192.0.2.10 agent`. `--no-headscale-dns` removes the server's
  copy and leaves the records.
- Add a [DNS VM](headscale-vms.md) only when devices should also use Unbound.

See [access modes](headscale-management.md#people-devices-and-access),
[managed public DNS](headscale-hosting.md#managed-public-dns) and
[tested scope](../testing/headscale.md).

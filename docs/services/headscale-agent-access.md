# Reach agent VMs from a phone or laptop

Run one small Headscale VM at home, join each agent VM, then open T3 Code from
your own devices at an address such as `https://agent-1.mesh.example.com`. The
controller runs every command over root SSH. This route needs no DNS VM.

All names and addresses are fictional. Replace them with your own.

## Before you start

- Forward TCP 443 and UDP 3478 to the control VM's LAN address. Do not forward
  SSH or T3. Add TCP 80 when you skip the Cloudflare token below.
- An ISP that shares one public address between customers (CGNAT) cannot forward
  ports. Host the control server on a small public VPS instead.
- When Cloudflare hosts your zone's DNS, create an API token from its **Edit zone
  DNS** template, limited to that zone. Save it on the controller:

```bash
install -m 600 /dev/null ~/headscale-dns-token
editor ~/headscale-dns-token    # paste only the token
```

The control VM keeps this token in a root-only file. It can change every record
in the zone, so use a zone without unrelated production services if you can.

## Create the control server

This uses a [registered Proxmox node](../operations/proxmox.md) named `pve1`.

```bash
basaltw setup server_lite 192.0.2.10/24 agent \
  --provision-on pve1 --name mesh-control --hostname mesh-control \
  --memory 2G --cores 2 --storage root local-lvm 16G \
  --gateway 192.0.2.1 --dns 192.0.2.1 \
  --ssh-access-source 192.0.2.0/24 \
  --headscale-zone example.com --headscale-dns-token-file ~/headscale-dns-token \
  --headscale-user alice --headscale-access personal \
  --ssl-email operator@example.com
```

`--headscale-zone` uses `vpn.example.com` for the server, `join.example.com` for
the device instructions and `mesh.example.com` for enrolled systems, and saves
the network as `mesh`. Options such as `--headscale-domain` change one name.

With the token, Basaltwater creates both public records, checks your Internet
address every five minutes and proves the names to Let's Encrypt through DNS.
Without it, point both names at your address yourself and keep them current.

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

Join one VM at a time. Its certificate gains the MagicDNS name, and setup prints
that address as **Web panel over Tailscale**.

## Add your phone and laptop

On each device:

1. Open `https://join.example.com`, install Tailscale and select your server.
2. Sign in. The page shows a command that contains an Auth ID.
3. On the controller, run `basaltw headscale-manage approve mesh` and type the
   last six characters of that Auth ID.
4. Open `https://agent-1.mesh.example.com/trust` and install that VM's
   certificate authority. Each agent VM has its own.
5. Open `https://agent-1.mesh.example.com`, sign in to the panel and choose
   **T3 Code → Pair a device**.

For the T3 desktop or mobile app, open that page on a computer, choose **Pair
another device** and scan the QR code or copy the link. If you opened the panel
at its LAN address, choose **Pair a device with Tailscale**. Links for the LAN
address, including those from `basaltw agent web pair`, stop working away from
home.

Turn off Wi-Fi on the phone and open T3 again to test access from outside.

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
- When setup reports an earlier Headscale version, patch the control server with
  `--headscale-upgrade`.
- To replace the DNS token, rerun the control server's setup or patch it with
  `--headscale-dns-token-file`. `--no-headscale-dns` removes the stored token and
  leaves the records.
- Add a [DNS VM](headscale-vms.md) only when devices should also use Unbound.

See [access modes](headscale-management.md#people-devices-and-access),
[managed public DNS](headscale-hosting.md#managed-public-dns) and
[tested scope](../testing/headscale.md).

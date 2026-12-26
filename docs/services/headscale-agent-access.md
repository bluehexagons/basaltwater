# Reach agent VMs from a phone or laptop

Run one small Headscale VM at home, enroll each agent VM, then open T3 Code from
your own devices at an address such as `https://agent-1.mesh.example.net`. The
controller laptop runs every command. This route needs no DNS VM.

All names and addresses are fictional. Replace them with your own.

## Prepare the network

| Item | Example |
| --- | --- |
| Control VM on the LAN | `192.0.2.10` |
| Control and join names, in public DNS | `vpn.example.com`, `join.example.com` |
| MagicDNS suffix, not in public DNS | `mesh.example.net` |

1. Point both public names at your Internet address. Dynamic DNS works.
2. Forward TCP 80, TCP 443 and UDP 3478 to the control VM. Do not forward SSH or T3.
3. On the LAN, resolve both names to `192.0.2.10` in your router's DNS unless it
   supports NAT loopback. Do not use `/etc/hosts`: cloud-init rewrites it on
   Proxmox guests at every boot.

An ISP that shares one public address between customers (CGNAT) cannot forward
these ports. Host the control server on a small public VPS instead.

## Create the control server

This uses a [registered Proxmox node](../operations/proxmox.md) named `pve1`.

```bash
basaltw setup server_lite 192.0.2.10/24 agent \
  --provision-on pve1 --name mesh-control --hostname mesh-control \
  --memory 2G --cores 2 --storage root local-lvm 16G \
  --gateway 192.0.2.1 --dns 192.0.2.1 \
  --ssh-access-source 192.0.2.0/24 \
  --headscale --headscale-name mesh \
  --headscale-domain vpn.example.com --headscale-base-domain mesh.example.net \
  --headscale-onboarding-domain join.example.com --ssl-email operator@example.com
```

Leave out `--headscale-public-ipv4` at home. Devices then find the relay through
the control name, so a changed Internet address needs no setup rerun.

Create your user, then let only personal devices start connections:

```bash
basaltw headscale-manage users-create mesh --name alice
basaltw headscale-manage access mesh --mode personal
```

## Enroll the agent VMs

For an existing VM with T3 Code:

```bash
basaltw patch 192.0.2.21 agent \
  --tailscale mesh --tailscale-tag tag:agent \
  --web-panel --ssl --web-panel-password \
  --access-source 192.0.2.0/24 \
  --access-source 100.64.0.0/10 --access-source fd7a:115c:a1e0::/48
```

Use the same options with `basaltw setup agent_vm` or `agent_vm_lite` for a new
VM. List every network that should keep access. The last two ranges are the
tailnet. Tailscale accepts enrolled devices ahead of UFW, so setup refuses to
join a VM whose source list leaves them out.

Enroll one VM at a time. The certificate gains the VM's MagicDNS name.

## Add your phone and laptop

On each device:

1. Open `https://join.example.com`, install Tailscale and select your server.
2. Sign in. The page shows a command containing an Auth ID.
3. On the controller, run `basaltw headscale-manage approve mesh --user alice`
   and paste only the Auth ID at the hidden prompt.
4. Open `https://agent-1.mesh.example.net/trust` and install that VM's
   certificate authority. Each agent VM has its own.
5. Open `https://agent-1.mesh.example.net`, sign in to the panel and choose
   **T3 Code → Pair a device**.

Use **Pair another device** to copy a link for the T3 desktop or mobile app.
From the controller, `basaltw agent web pair 192.0.2.21 agent` prints one too.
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
  devices and relayed connections need it. [Back it up](headscale-recovery.md).
- Add a [DNS VM](headscale-vms.md) only when devices should also use Unbound.

See [access modes](headscale-management.md#people-devices-and-access) and
[tested scope](../testing/headscale.md).

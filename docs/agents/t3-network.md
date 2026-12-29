# Network access and trust

[Documentation index](t3-code.md)

## Network behavior

### Connect a browser or app over the LAN

On a Debian VM that already runs T3, allow the VM's private LAN to reach
T3 over HTTPS and the standalone pairing portal, if enabled.

```bash
basaltw patch 192.168.1.61 agent --web-interface-lan
```

For a new VM, include `--web-interface t3code --web-interface-lan` in setup.
The controller uses the VM's configured private subnet for each address
family. Otherwise it infers an IPv4 `/24` or IPv6 ULA `/64` from the target
address or hostname. Add `--dry-run` to setup or patch to check the inferred
LAN and all allowed T3 clients before applying changes. If no private subnet
can be inferred, setup stops and asks for explicit sources.

To remove the inferred networks, run
`basaltw patch 192.168.1.61 agent --no-web-interface-lan`. Explicit client
addresses and general grants stay in effect. To allow just a laptop on a
VM without general grants, switch off LAN access and specify its address.

```bash
basaltw patch 192.168.1.61 agent --no-web-interface-lan --web-interface-source 192.168.1.42
```

Repeat `--web-interface-source` for each client you want to keep, including
any phone that will scan a pairing code. The LAN flag leaves the main web
panel, SSH and other services alone. General `--access-source` and
`--lan-access` grants apply to T3 and other services.

1. Use the HTTPS URLs printed by setup. For a VM-local certificate, verify and
   [trust the VM CA](../services/client-ca-trust.md) on each client first.
2. In the HTTPS panel, choose **Agents → T3 Code → Pair a device**. With the
   standalone portal, open its HTTPS address for this browser or append
   `/devices` for the app. See [device pairing](../services/device-pairing.md).
3. Without either pairing page, run `basaltw agent web pair 192.168.1.61 agent`
   on the controller. Open the one-time URL in the browser or paste it into
   the T3 Code app. Create a separate link for each device.

Even on [`agent_vm_lite`](agentic-vms.md#a-low-memory-coding-vm), a trusted
source enables the T3 HTTPS route. A lite VM with no sources only installs
the gateway for T3 if the HTTPS panel or standalone portal is enabled.
Without either, use SSH or T3 Connect.

### Listener and firewall settings

The default T3 backend is `127.0.0.1:3773`. The gateway accepts the selected
clients while the HTTP listeners stay on loopback. Saved bindings, including
older wildcard choices, survive a refresh. To close direct HTTP on an existing
VM, include `--web-interface-host 127.0.0.1` and keep the HTTPS client list.

Direct HTTP can expose T3 credentials and pairing links without encryption.
For a controlled test environment, a non-loopback bind requires a private
source such as the VM's LAN or a specific client address.

```bash
--web-interface-host 0.0.0.0
--web-interface-source 192.168.1.0/24
```

To reach T3 from outside the LAN without exposing it to the Internet, use a
[private Headscale network](../services/headscale-agent-access.md). The gateway
certificate then also covers the VM's MagicDNS name.

Setup preserves the T3 HTTPS forward and its public port when removing the
standalone portal on a full profile or a lite host with allowed clients or
the HTTPS panel. Use `--no-web-interface-source` to clear the explicit T3
client list independently of `--web-interface-lan`.
A lite host with no remaining sources or enrollment pages removes both
managed forwards on setup.
`--no-web-interface` stops the managed T3 listener and removes its published
routes and pairing portal while preserving T3 data.
The T3 and standalone pairing HTTPS routes use the current T3 source selection.
Changing that selection removes previously managed exceptions from both routes.
Without any sources, those HTTPS routes accept loopback connections only. Use the URL
printed by setup. If it names a public TLS hostname, resolve that name to
loopback on the machine accessing the gateway locally so the certificate
continues to match.

A non-loopback bind is rejected unless UFW is active and a private or
non-global allowlist is present. Basaltwater reconciles only its own labeled
UFW rules and refuses conflicting unmanaged rules on the managed ports.
T3 supports loopback literals, `localhost`, and the wildcard binds `0.0.0.0`
and `::`. Specific non-loopback addresses are rejected because readiness and
administrative pairing require a local loopback connection. Use a wildcard
only for direct HTTP. Local checks try both loopback
families for `localhost`. IPv6-only listeners use IPv6 loopback for readiness
and their managed HTTPS forwards, including the pairing route.

The optional standalone pairing broker uses port 3774 by default. Its Basic Auth
credential is staged for setup and is not written to the saved setup command.
Prefer the HTTPS endpoints printed during setup.
Opening the protected HTTPS endpoint completes browser pairing and opens T3
automatically. Its `/devices` page retains manual enrollment and links to native
T3 Connect controls, with host CLI guidance for headless servers. Use the primary
T3 HTTPS URL after pairing. If a saved browser session stops working, reopen the
HTTPS panel's **Pair a device** page or the standalone portal to enroll again.
See [device pairing](../services/device-pairing.md) for origin and cookie diagnostics.

### Direct connections for T3 Connect devices

From 0.1.18, a server with T3 Connect on and no chosen bind address also listens
on its private LAN and Tailscale addresses. Signed-in desktop and mobile apps
then connect directly, over plain HTTP. On a Linux VM only Tailscale opens.

Managed Debian and CachyOS web services set their bind address, so an update
never opens this listener. They keep using T3 Connect, the managed HTTPS route or
the bind you selected. The desktop apps on CachyOS and Windows do open it.
Their firewall decides who can reach the port.
[CachyOS](../workstations/cachyos-t3-code.md#t3-code-desktop)
· [Windows](../../common/agent_skills/basaltwater-project-development/references/t3-platforms.md#desktop-app-network-and-tray)
· [Upstream remote access](https://github.com/pingdotgg/t3code/blob/v0.1.18/docs/user/remote-access.md)

### Browser authentication diagnostics

An unpaired browser can report WebSocket authentication failures while showing
the native pairing form. A bare URL has not enrolled that browser; complete
the normal pairing flow before judging authenticated WebSocket access.

On T3 v0.0.45, cloud-account sign-in at a private HTTPS origin can return
HTTP 400 from `clerk.t3.codes` with a production-key domain error requiring
`t3.codes`. T3 loads its browser cloud-account provider from its bundled public
configuration; see the upstream [app entrypoint](https://github.com/pingdotgg/t3code/blob/v0.0.45/apps/web/src/main.tsx)
and [browser auth shell](https://github.com/pingdotgg/t3code/blob/v0.0.45/apps/web/src/components/clerk/BrowserManagedAuthShell.tsx).
This browser cloud-account flow is separate from native pairing and gateway
trust. Keep cloud-account sign-in unverified on that origin; a Clerk domain
rejection does not establish a TLS or native pairing failure. Preserve the
managed authentication policy and upstream assets.

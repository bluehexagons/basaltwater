# Network access and trust

[Documentation index](t3-code.md)

## Network behavior

The safe default is loopback:

```bash
--web-interface t3code
--web-interface-host 127.0.0.1
--web-interface-port 3773
```

On the [`agent_vm_lite` profile](agentic-vms.md#a-low-memory-coding-vm), setup
publishes the managed T3 HTTPS route when you enable the HTTPS web panel or
explicitly select `--device-pairing t3code`. A lite setup with neither option
can use SSH, T3 Connect, or an existing external HTTPS endpoint.

On all managed Debian profiles, `--web-interface-source` adds HTTPS clients
while new T3 and pairing HTTP listeners stay on loopback. Saved bindings,
including older wildcard choices, survive a refresh. To close direct HTTP on
an existing VM, rerun setup with `--web-interface-host 127.0.0.1`
and keep the trusted source selection for HTTPS.

Other managed T3 setups publish an HTTPS endpoint through the shared gateway. Use
direct HTTP only over localhost or in a controlled test environment. Direct
HTTP can expose T3 credentials and pairing links without encryption. For a
non-loopback bind, declare private source networks:

```bash
--web-interface-host 0.0.0.0
--web-interface-source 192.168.1.0/24
```

To reach T3 from outside the LAN without exposing it to the Internet, use a
[private Headscale network](../services/headscale-agent-access.md). The gateway
certificate then also covers the VM's MagicDNS name.

Setup preserves the T3 HTTPS forward and its public port when removing the
standalone portal on a full profile or a lite host with the HTTPS panel. A
lite host with neither web option removes both managed forwards on setup.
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
with the source allowlist for LAN access. Local checks try both loopback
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

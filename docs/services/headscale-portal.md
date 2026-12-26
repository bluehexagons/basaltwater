# Headscale administration in the Web Portal

The Headscale page is available when root setup observes a managed local
Headscale installation and exports `features.managed_headscale` in the portal
manifest. An external registry entry cannot enable administration. Proxmox
panels retain their restricted scope. Rerun portal setup after installing
Headscale. The private Headscale manifest keeps its existing permissions.

The page shows the server's version, access mode, last backup, public certificates,
alerts and [check results](headscale-hosting.md#server-checks-and-alerts), then its devices
and people. Links to agent VMs open their panels at their MagicDNS names.

To add a device, open the join page on it and sign in. In the portal, choose the
person and type the last six characters of the Auth ID that the device shows, or
paste the whole command. Take the code from the device itself: anyone can open a
sign-in page on a public server. The server finds the waiting device, as
[`headscale-manage approve`](headscale-management.md#people-devices-and-access)
does. Codes expire after 15 minutes.

You can also create a person, sign out a personal device and remove a device.
Remove a person's devices before deleting the person. The page shows the access
mode; change it with [`headscale-manage access`](headscale-management.md#people-devices-and-access).

## Open it on a control server

```bash
basaltw patch 192.0.2.10 agent --web-panel 9443 --ssl --web-panel-password --lan-access
```

Headscale needs TCP 80 and 443 open to the internet, so setup refuses a panel on
those ports. `--lan-access` limits the panel to the server's LAN. Do not forward
its port. The control server is not on its own tailnet, so the page works only at
home or over another route to the LAN.

## Reviews

Every mutation creates a separate privilege review requiring an explicit decision
through the existing approval service. Portal sign-in and T3 pairing do not
approve mutations. The review states the exact effect, such as the person, the
code and what the device will reach. The broker rebuilds that text before it
acts, so a renamed or removed person or device invalidates the review. With
[approvals in the same panel](../agents/privilege-approvals.md) the page opens
the review; otherwise it opens the request list.

Inspection uses only the broker's authorized requester UID; the portal never
connects to the native socket or reads the database or API keys.
Authenticated SSH administration remains the independent recovery path.
Each review records and displays the trusted managed endpoint. Execution checks
that endpoint again when claiming the review and inside the native adapter;
a changed endpoint requires a fresh review, and invalidation discards any staged
registration input. Browser input cannot select a different administrative endpoint.

Registration input lives only in broker memory for at most five minutes. Durable
plans and reviews contain an opaque token bound to the account, selected user,
operation and exact request digest. Execution consumes it once after approval.
Denial, cancellation, expiry and restart discard it. A lost acknowledgement does
not authorize replay: inspect requests and nodes before initiating and verifying
a fresh native registration. Failed or uncertain executions are never retried.
The Auth ID does not appear in argv, SQLite, review pages or error responses;
only its last six characters do.
The broker retains at most 4096 in-memory input digests to reject duplicate
submissions during its lifetime; reaching that bound refuses further inputs.

Observed native device expiry is distinct from the one-hour bootstrap-key
lifetime used by authorized machine controllers. The page issues no machine
keys. Revoking a bootstrap key does not establish removal of an enrolled node;
verify native node revocation against its connected client.

Integration uses the lazy `lib.headscale.admin.execute_admin_action(action,
parameters, expected_endpoint=reviewed_endpoint)` adapter. Fixed actions are
users_list, users_create, users_delete, nodes_list, register, node_expire and
node_delete. Native errors and mutation
payloads are never exported. Inventory exports only typed identity, ownership,
address, tag, online and observed-expiry fields, the public control and MagicDNS
names, and the server status above. It is bounded to 200 records per list
and the broker response limit. Larger inventories require SSH inspection.

Installed Debian checks cover authenticated HTTPS inspection, reviewed native
user and node actions, Auth ID approval/denial, expiry and replay refusal,
and revocation that persists across a client restart. The public onboarding
origin has no administrative capability. See [qualification](../testing/headscale.md)
for the browser, mobile and Firefox ESR cases that still need coverage, and
[personal enrollment](../plans/headscale-enrollment.md) for the authority boundary.

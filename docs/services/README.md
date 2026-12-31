# Services and deployments

Use these guides to deploy applications, configure web access, and operate
Basaltwater's optional services. For host-level operations, see
[Operations](../operations/README.md); for shared data and backup procedures,
see [Storage](../storage/README.md).

| Guide | Use it for |
| --- | --- |
| [Build systems and examples](build-systems.md) | Choose target builds, selected builders, webhooks or Actions runners; enroll, deploy and maintain a builder |
| [Build operations](build-operations.md) | Add sites, update enrollment snapshots, diagnose refusals and choose capacity maintenance |
| [Deployments and manifests](deployments.md) | Deploy repositories, static sites, services, and multi-component manifests |
| [Deployment safety](deployment-safety.md) | Persistent data, verified backups, rollback, and safety boundaries |
| [Release and live checks](release-and-live-checks.md) | Reject a release that fails its own check, and watch public services from another machine |
| [Internal web and previews](internal-web.md) | Internal HTTPS, live previews, TLS trust, and cleanup |
| [Signed webhook builds](webhook-builds.md) | Signed webhook intake and shared worker behavior |
| [GitHub runner](github-runner.md) | Set up and register a dedicated Debian runner through setup or the panel |
| [GitHub runner operations](github-runner-operations.md) | Identity gate, isolation, recovery and live qualification |
| [Multi-repository builds](github-runner-repositories.md) | Choose runner registrations and dependency checkouts |
| [Cloudflare tunnels](cloudflare.md) | Public ingress, tunnel setup, firewall policy, and webhooks |
| [Agent VMs from a phone or laptop](headscale-agent-access.md) | Set up a private network for remote T3 Code access and choose who can connect |
| [Headscale and Unbound VMs](headscale-vms.md) | Provision separate control, DNS and application VMs; enroll, publish DNS and operate the group |
| [Native network setup](headscale-setup.md) | Compose optional hosting, clients and Unbound in the required order |
| [Headscale hosting](headscale-hosting.md) | Native control server, relay, TLS and managed adoption |
| [Headscale management](headscale-management.md) | Manage people, devices and access; bind SSH authority and enroll tagged machines |
| [Headscale onboarding](headscale-onboarding.md) | Static HTTPS instructions and personal-device registration |
| [Headscale administration](headscale-administration.md) | Reviewed user and node administration and SSH recovery |
| [Headscale DNS publication](headscale-dns.md) | Verify an independent peer before publishing, replacing or withdrawing a resolver |
| [Unbound](unbound.md) | Overlay-only recursive DNS, DNSSEC and reviewed local records |
| [Network recovery](headscale-recovery.md) | Private backups, stopped-service restore and guarded recovery |
| [Gogs](gogs.md) | Self-hosted Git, SSH access, storage, and updates |
| [HomeBox](homebox.md) | Inventory setup, onboarding, updates, health, and backup/restore |
| [Antistatic integration](../integrations/antistatic/README.md) | Optional lobby server, reports, STUN, database and development workflows |
| [Notifications](notifications.md) | Webhook, mailbox, and panel delivery and alert interpretation |
| [Web panel](web-panel.md) | Install and operate the authenticated machine dashboard |
| [Shares & Data](shares-data.md) | Browse managed shares, backup/sync routines and recorded scrub findings |
| [Web panel reference](web-panel-reference.md) | API, data limits, diagnostics, and access boundaries |
| [Authentication hardening](authentication-hardening.md) | Reachability, rate limits, temporary bans, and verification |
| [Protected device pairing](device-pairing.md) | One-time provider links, rotation, and removal |
| [Client CA trust](client-ca-trust.md) | Enroll and troubleshoot private certificates on client devices |

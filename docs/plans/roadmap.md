# Project roadmap

Basaltwater reconciles infrastructure on Debian and Proxmox. Changes validate
requested state, limit the scope of mutation, verify the result and preserve a
recovery path. The [plan index](README.md) links scoped work, and the
[release matrix](../release-qualification.md) governs publication.

## Priorities

| Work | Next outcome |
| --- | --- |
| Stable v2.0.0 | Qualify the exact candidate on the required profiles, upgrade paths, recovery boundaries and published artifacts. |
| Shared Debian build and CI host | On-demand builds, signed webhooks and Actions runners share capacity and draining. Extend the [shared-host qualification](cicd-manifest-reuse.md) to broader GitHub scopes and events, public ingress and process loss. Webhook-triggered deployment and publishing are later work. |
| Build and target recovery | Qualify conversion on small disposable hosts, retained artifact and record rotation, interruption beyond release activation and off-host restore. [Lifecycle plan](build-conversion-storage.md) |
| Remote access with Headscale | Qualify public certificates, a changing public address, real phone and desktop clients and off-host restore. [Headscale plan](headscale.md#remaining-qualification) |
| Web build and delivery | Compare a rehearsed release with the same project behind its deployed proxy. Use output limits and page measurements in project CI. [Web workflow](../agents/web-development.md) |
| Read-only planning and drift | Define an observation contract for services, managed files, packages and deployments. Represent unavailable facts and recheck observations before applying changes. |
| Agent tools and compatibility | Apply the [shared tool contracts](agent-tool-interface-switch.md) and define the upgrade baseline for the [v2 compatibility cut](v2-compatibility-cut.md). |
| Network and security | Qualify supported-platform security changes and reviewable Proxmox firewall updates with connectivity confirmation and timed rollback. [Security checks](security-configuration.md#verification-and-release-qualification) |
| Deployment secrets | Qualify native delivery, rotation, rollback and reboot for implemented target-owned runtime bindings. [Secret-reference plan](deploy-secrets.md) |

[Testing coverage](testing-coverage.md) summarizes selected checks and their
limits. [Build systems](../services/build-systems.md) describes supported
setup and artifact delivery.

## Later scope

- [Certificate management and software signing](trust.md) start with read-only
  certificate inventory and independent verification of release artifacts.
- Native Windows builders and broader platform support follow the Debian build
  host. [Windows plan](windows-support.md) · [Mobile proposal](mobile-agent-support.md)
- Game publishing and public release communications need provider and rendering
  acceptance. [Publishing plan](game-publishing.md) · [Communications plan](game-release-communications.md)
- Application services and new build adapters need their own ownership, update,
  recovery and qualification contracts.
- [Basaltide](https://github.com/Basaltide/Basaltide) owns its distribution
  plans, image recipes and release criteria.

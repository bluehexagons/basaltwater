# Testing methodology and environments

## How evidence is classified

| Evidence | What to record |
| --- | --- |
| Automated | Contract, fixture and failure-path coverage. Identify mocked system calls and isolated inputs. |
| Native component | Actual package, service, OS or filesystem boundary exercised. Identify setup shortcuts and preinstalled dependencies. |
| Selected live workflow | Public entry point, actual installed revision, observed behavior, rerun/reboot or recovery where applicable, and unrun cases. |
| Exact release qualification | The required case on the intended tag's commit. Use the [stable matrix](../release-stable-matrix.md). |
| Owner report | Observed or reported scope, with execution date and revision listed as unknown if unavailable. A setup selection by itself does not qualify its tool or service. |

Record exact revisions, date, environment, outcome, skips and private evidence
location. Keep retries and uncertain results identifiable. Distinguish HTTP,
interactive browser and actual worker effects. State whether a reboot or
client reconnect was independently verified. Update the current public summary
in place and retain raw evidence privately.

## Environments

| Environment | Appropriate qualification |
| --- | --- |
| Physical Proxmox | Host and guest lifecycle, storage and maintenance; cluster and off-host cases need additional hosts. |
| Debian QEMU and LXC | Server, agent, deployment, and recovery; LXC shares the host kernel. |
| Disposable storage | Mount, filesystem, integrity and restoration; physical disconnect and endurance need separate scope. |
| CachyOS KDE and native Windows 11 | Native desktop, hardware and platform development workflows with a suitable account/session. |
| WSL and browser | Qualify the actual distro, client and provider. Repeat applicable cases independently from the host OS or browser fixture. |

Use [contributor checks](../agents/contributing/README.md#standard-checks) for
fast, scoped and CI-equivalent commands. Browser and native hardware cases are
separate. Consult the [platform index](features.md), [workflow examples](workflows.md)
and [bounded Proxmox procedure](continuing.md).

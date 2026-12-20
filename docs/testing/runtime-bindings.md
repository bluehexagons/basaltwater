# Runtime binding qualification

Disposable Debian 13 native probes at `94477d18` and `eacbfd23` used real
systemd, service accounts, artifact admission and Nginx.

| Boundary | Verified result |
| --- | --- |
| Ordinary deployment | The target rejected a missing binding before release creation. Build accounts lacked access to the root-owned registry and values. The service received the value through systemd. |
| Rotation and rollback | Ordinary and retained-artifact deployment read a new binding. An unhealthy activation restored prior unit, release and environment while preserving both files. |
| Grant revocation | Missing authorization refused admission. A grant revoked after staging refused activation and retained the original reservation. Revoked retained refresh left release and PID intact. |
| Managed SSH delivery | The installed forced command accepted pinned preflight, reservation, artifact streaming, activation and status and refused an arbitrary shell command. |
| Privacy and reboot | Target output omitted values and private paths. Values were absent from build/release metadata, units and logs. Verified private HTTPS and admission/service state survived reboot. |

## Remaining boundaries

Qualify a complete selected-build controller setup with a real remote worker,
public ingress, interrupted activation, concurrent edits and power loss.
Revocation affects future deployments. Restart the service according to the
[binding guide](../services/runtime-bindings.md) to clear values from a running
process. Automated rotation, consumer inventory and file retirement remain
planned.

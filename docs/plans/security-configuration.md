# Security configuration qualification

Use the [security rollout guide](../security-rollout.md) to apply fixes to
existing deployments. The [stable release matrix](../release-qualification.md)
owns exact-candidate qualification. [Authentication hardening](../services/authentication-hardening.md)
and [transaction recovery](../operations/transaction-recovery.md) describe
current behavior and operator procedures.

## Verification and release qualification

| Area | Open deployment checks |
| --- | --- |
| Management access and enrollment | Verify managed guest enrollment, first-time firewall activation on an isolated single-node Proxmox host and policy preservation in a multi-node cluster. Keep independent management access throughout. |
| Workstation privilege and remote desktop | Qualify privilege execution on its supported hosts, Guacamole login, private T3 pairing and supported xRDP security update paths. Exercise the browser after managed Node refresh. |
| Ingress and certificates | Qualify external Cloudflare tunnel reachability over IPv4 and IPv6. Verify existing listener and source policy survive rerun and interrupted activation. Use HTTPS for panel and administrative routes crossing shared networks. |
| Storage | Exercise CIFS rollback across distinct live servers, including restoration of the prior endpoint and its credentials. |

Authenticate the intended connection, verify authorization and observe failures
and recovery separately. Distinguish mocked, component, installed and complete
release checks. Record the exact candidate and results in the owning
[qualification catalog](testing-coverage.md).

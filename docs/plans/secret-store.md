# Brokered secret store

Status: the store, Secrets pages, controller commands, grants, SSH key sockets
and certificates are implemented. The [guide](../agents/secrets.md) covers use
and the [broker policy](../agents/privilege-broker-policy.md#stored-secrets) its
boundaries. Next action: choose from the follow-up work below once the store has
been in daily use.

## Outcome

An agent can see which credentials exist and what they are for. It saves and
reuses its own without approval, and uses the owner's only as the owner allows,
one at a time or as a group. The owner manages both with the panel login.

The store lives on the machine that runs the broker. It is not a sync service,
and it does not replace [runtime bindings](../services/runtime-bindings.md) or
controller-side [workspace credentials](../agents/credentials.md).
The [password management proposal](password-management.md) covers personal
vaults, browser use and delivery of selected credentials to other machines.

## Decisions to keep

- **One login.** Secrets use the approval queue, pages and panel login. A second
  password would add little, since the same login already approves root commands.
- **Operator-controlled sudo.** [Password-required sudo](../agents/secrets.md#before-you-start)
  permits reviewed grants when only the operator can authenticate. Passwordless
  rules and other root-equivalent groups block them.
- **Prefer use over reading.** The owner's private keys are used through a socket
  or a certificate and never handed over.
- **Grants cover what was reviewed.** They record each secret's version, never
  include strict or private ones through a group, and live only in memory.
- **Grants follow the thread.** In T3 Code they survive an agent restart, because
  losing access mid-task would push agents toward keeping copies.
- **Agents own `agent/`.** They cannot write elsewhere, lower a level or delete
  permanently.
- **Records, not probes.** Cleanup judges from use and duplicates. Trying a
  credential could trigger a login ban.

## Follow-up work

| Work | Notes |
| --- | --- |
| Temporary credentials | Providers that create an account or token for a grant and remove it when the grant ends. Each needs a stored administrator credential, root code for that system, cleanup that survives restarts and a sweep for leftovers. Set an expiry on the target too. Entries already carry lifetimes, and certificates cover SSH today |
| Reviewed commands | Run an exact approved command that receives a value the agent never sees, as a job under a transient user with `LoadCredential=`. Show every file it names at review and redact shared output |
| Values agents cannot read | Bars reading a value, leaving only reviewed commands. Needs those first |
| SSH destination limits | `ssh-add -h` with pinned host keys stored beside the key. Test against a client that skips session binding |
| T3 Code provider | Lets T3 settings and tools use an open secret without retyping. Needs a T3 Code change |
| Passkey confirmation | A second check for strict secrets and exports |
| Other consumers | Setup and [runtime values](deploy-secrets.md) resolving from the store, and external sources behind the same entries |

## Acceptance

Checked on 2026-12-22 with a disposable Debian VM, real Nginx, systemd and
OpenSSH, and with Chromium and Firefox against a hostile panel process:

- No approval or secret page can be read or decided by the panel.
- The requester cannot read the store directly. At the time, membership in
  `sudo` blocked all grants. The current policy is described above.
- Group, single and strict access behave as reviewed. Another thread is refused.
- A key socket refuses processes outside its session and closes when access ends.
- An SSH server accepts an issued certificate, and other accounts are refused.
- Backups restore through the panel and the controller. Values appear in no log.
- The store survives setup reruns.

Tests in `tests/test_secret_*.py` and `tests/test_privilege_secrets.py` cover
levels, limits, expiry, rotation, imports and errors.

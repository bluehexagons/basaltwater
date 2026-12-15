# Debian T3 service

## Service and logs

Run as the service account. Pick one source. For redacted events choose
a new file in an existing private directory.

```bash
basaltw agent diagnostics --service t3code.service --window 1h \
  --summary --output /absolute/private/new-evidence.json
```

Check collection issues, exit and saved events. The summary counts events.
A failed save can print them. Inspect startup privately when needed.

```bash
systemctl --user status t3code.service
journalctl --user -u t3code.service -n 100 --no-pager
tail -n 100 ~/.t3/userdata/logs/boot-service.log
```

The unit and `t3code.service.d/basaltwater.conf` live under
`~/.config/systemd/user`. Check [bind overrides](updates.md#service-environment-and-maintenance).
Managed startup filtering covers tokens, pairing URLs and QR rows, including
older numbered rotations on first use. Redact provider and application output.
Leave active logs to managed rotation.

| Observation | Check |
| --- | --- |
| Slow boot | Allow 30 minutes for migration. Inspect the original invocation before [recovery](updates.md). Never launch a second server. |
| Local HTTP ready, Connect slow | After recovery compare `basaltw agent doctor --t3-connect` registration times across starts. Check `ipv6_dial_error` for route errors or timeouts even on HTTP/2. See [relay diagnostics and QUIC fallback](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/t3-service.md#diagnose-repeated-relay-transport-stalls). |
| Preview timeout | Check other operations. A test may deliberately wait for a timeout. |
| Sleep inhibition denied | Check `t3 policy show` and **Settings → Maintenance**. Debian setup defaults keep-awake off for containers and VMs with logind idle action `ignore`. Preserve host power and access rules. |
| Missing executable | Check selected providers before proposing installation. |
| `SourceControlProviderError` with unknown provider | Confirm whether the repository intentionally lacks a remote and local Git works. |

## Pairing and browser sessions

1. Confirm the running version with `basaltw agent doctor --capability t3code`.
   Check `command -v t3` and `t3 --version`. Setup preserves existing commands.
   `~/.local/bin/basaltwater-t3code-pairing-provider` selects the managed runtime.
   Resolve version mismatches at the arranged restart. A newer auth CLI can
   migrate an offline database. Pairing and Connect probes need a running match.
2. For authorized enrollment run `basaltw agent web pair HOST USER` on the
   controller or `t3 pair` on the host. Alternatives include the HTTPS
   panel's **T3 Code → Pair a device** and the standalone portal's `/devices`.
   Keep the one-time URL private. Use the full link once, then the primary URL.
3. An unpaired browser can show a key form and log WebSocket auth errors.
   For repeated prompts check hostname, scheme and cookies. Reopen the
   protected entry. Compatible [direct sessions](https://github.com/pingdotgg/t3code/blob/v0.1.11/docs/user/remote-access.md#pair-over-a-lan-or-private-network)
   renew in use. Re-pair expired sessions.
4. Compare route grants using `permissions` in authenticated `/api/auth/session`.
   Empty grants nothing. Legacy `scopes` omits granular permissions.
   Keep cookies and responses private. [Contract](https://github.com/pingdotgg/t3code/blob/v0.1.8/packages/contracts/src/auth.ts)
   · [Connect approval](operations.md#connect-device-approval)

## Server-side Git

Check `gh auth status` and `git config --global --get` for `user.name`,
`user.email` and `init.defaultBranch` as the target user. Keep HTTPS and the
GitHub CLI helper. Never expose `~/.config/gh/hosts.yml` or tokens.

Setup defaults to `main` and preserves explicit defaults. If needed, rename
an unborn branch with `git branch -m main`. Commit before adding branches.

# Agent maintenance holds and configuration

[Documentation index](maintenance.md)

## Agent Maintenance Holds

Before starting agent work that must survive the normal automatic-restart
window, create a bounded hold as the account that owns the agent tools:

```bash
basaltw agent maintenance hold --hours 8
basaltw agent maintenance status
basaltw agent maintenance release
```

The hold is a private, atomic file below the account's home and expires without
manual cleanup. Durations are limited to 1–72 hours. Creating another hold
renews it; release is idempotent. The same operation can be requested from a
control system with `basaltw agent maintenance hold HOST USER --hours 8`.

When a restart is pending, the restart job checks live agent work owned by the
configured setup account. T3 Code's open orchestration database supplies run
and provider-turn status, including when `statev2.sqlite` is symlinked to
another location. Queued work, requests waiting for human input, and activity
predating the current server process do not block a restart. This applies to
all providers managed through T3, including native subagents and
background commands that outlive their parent turn. A request waiting for human
input does not hide work in another provider turn or child. Passive monitors,
abandoned rolled-back work and Claude `/loop` or cron jobs between runs do not
count as executing background tasks. Those jobs live in the Claude process, so
hold the host when a schedule must survive the restart window.
Standalone Codex turns are detected
from lifecycle events in rollouts held open by the provider. Executing Codex
`exec`/`review`, including scheduled tasks with global options before the
subcommand and no saved rollout, Claude `--print` with text input, OpenCode `run`, and
single-prompt Antigravity `-p`/`--print`/`--prompt` commands (with default
`text` input) also count as work.
An open Codex Cloud terminal alone is idle for this check. A running local
`codex exec --cloud` process counts as work while it stays attached.
[Codex CLI 0.175.0](https://github.com/openai/codex/releases/tag/rust-v0.175.0)
Standalone interactive Claude, OpenCode, and Antigravity sessions, Claude
and Antigravity `--input-format stream-json` connections, and persistent
Antigravity modes such as `agy acp`, `agy --hub`, and `agy remote-control` do not
defer a restart, because an open session does not show whether it is working.
Streaming Claude's output alone still counts as a one-shot command with text input.
A provider command line that cannot be read or classified, such as a Codex
option this check does not know, is treated the same way. Create a hold
only when such work must cross the restart window.
For T3 Workflows, this activity check covers executing provider turns and
code steps recorded by the current server. When T3 keeps a runner registry,
the check also requires a runner heartbeat from this server session.
A code step can still be active while a sibling waits. T3 persists completed
step results and human waits. Runs waiting for a workflow concurrency limit
or named pool can resume when capacity returns. Check the run and pool after
maintenance before repeating its trigger. The restart check also covers code
cleanup started by a cancelled workflow's `onEnd` handler. Use a bounded
hold for external work that continues after its workflow step returns.
[T3 Workflows](https://github.com/pingdotgg/t3code/blob/v0.1.13/docs/user/workflows.md)

Lingering login managers, background sessions, idle logins, idle provider
servers, open terminals, tmux/screen, build/Git processes, and processes merely
sitting in worktrees do not count as agent work. SSH/desktop logins alone do not
defer restarts on hosts configured with coding agents; hosts without coding
agents still protect non-idle human logins. A headless `cron`, `crond`, `atd`
or `systemd-user` session with no terminal and an unspecified session type
does not count as a human login, even if logind reports it as active.
SSH sessions retain the usual idle check. Use a bounded hold for independent
work that needs protection, such as an unattended build.

The job records only workload categories. It reads T3 status/time metadata,
workflow step kinds and runner heartbeats, background-task kinds and
persistence flags, bounded provider command arguments, and Codex rollout
tails locally. Rollout inspection is limited to files held open by a provider.
The check can skip protected descriptors of unrelated processes such as the
login manager. An unreadable process list, inaccessible T3 server descriptors
or a failed T3 database query still defers the restart. See
[restart diagnostics](maintenance-timers.md#check-why-a-host-has-not-restarted).
An invalid hold
also fails safe and is visible in `basaltw agent doctor --capability host`;
release and recreate it. The configured forced-restart deadline still overrides
known sessions, holds, and workloads after its maximum deferral period.

These changes take effect on managed systems after their setup is refreshed;
updating the orchestration checkout alone does not replace installed services.

## Related Configuration

- `--auto-restart` / `--no-auto-restart` controls normal automatic restarts.
- `--auto-restart-force-days N` sets the maximum deferral period; `0` disables
  forced restarts.
- `--auto-restart-grace N` sets the warning period before a restart.
- `basaltw agent maintenance hold|status|release` manages a temporary,
  per-user automatic-restart hold without changing the host's saved policy.
- Notification targets configured with `--notify` receive important maintenance
  failures and successes where the service supports notifications.
- Security monitoring always collects and logs locally. Without `--notify`, it
  does not send events off-host.

On XRDP hosts, the security monitor validates certificate/key syntax, match,
expiry, private-key permissions, and daemon readability. It notifies only when
health changes (including recovery or certificate fingerprint rotation), while
an unusable pair keeps the service result failed until repaired. The warning
window is 30 days. The monitor never logs or records private-key contents.

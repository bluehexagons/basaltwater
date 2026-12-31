# Privilege approvals

The web panel installs the approval service by default. Open **Admin controls →
Requests → Review all requests** to review, approve or deny exact
actions using the panel login. Host administration, agent service prerequisites,
Samba changes, storage operations and
[access to stored secrets](secrets.md#approve-access) share this queue. Nothing
runs just because you open a review.

For common host maintenance, open **Admin controls → Host actions**, click the
action row, review its effects, then approve once. Restart defaults to five
seconds after scheduling, with an explicit two-minute warning option. These
focused reviews create no request until approval and expire after five minutes.
The standalone panel offers the same catalog through **Host actions**, with
availability reasons for actions blocked by policy or outstanding maintenance.

Use `--no-privilege-broker` to disable approvals. An omitted option preserves
the saved choice on patches. Integrated approvals follow the panel's HTTP/HTTPS
configuration. Use `--ssl` to protect the login and let the approval pages
[refuse requests from other pages](privilege-broker-policy.md#trust-boundaries).

## Use only the web panel on an agent VM

Choose the approval interface and the coding account's privileges separately.
On a new VM, the following choices apply unless you select another account
policy.

| Options | Approval login | Direct sudo |
| --- | --- | --- |
| `--web-panel` or `--web-panel --privilege-broker` | Web panel | Password required |
| `--web-panel --approval-panel` | Web panel and separate HTTPS login, one shared queue | Password required |
| `--web-panel --no-privilege-broker` | Approvals disabled | Password required |
| `--web-panel --no-sudo` | Web panel | Removed |
| `--approval-panel` | Separate HTTPS login | Password required |
| `--approval-panel --no-sudo` | Separate HTTPS login | Removed |

Ordinary command reviews work with either account policy. On HTTPS panels,
[protected secret grants](secrets.md#before-you-start) also work with
password-required sudo when only the operator can authenticate.
Passwordless sudo and other privileged groups such as `docker` block grants.

```bash
basaltw setup agent_vm 192.0.2.21 agent --codex \
  --web-panel --ssl --web-panel-password --privilege-broker

# Switch a saved agent VM with an existing web panel to integrated approvals.
basaltw patch 192.0.2.21 --privilege-broker --dry-run
basaltw patch 192.0.2.21 --privilege-broker
```

On first setup, enter the web panel password at the prompt. Open
`/approvals` on the panel using that same login. No second password or port
is needed. A patch without a username uses the saved account. Switching an
agent VM with a standalone listener to `--privilege-broker` removes that
listener and its separate credentials. Leave out both standalone password
flags, since supplying either one selects a standalone listener.

## Keep both approval logins

Use `--web-panel --approval-panel` together. The main panel includes the
broker, so leave out `--privilege-broker`. Both panels review the same
requests. The main panel uses its usual login at `/approvals`. The standalone
panel uses the same username and a separate password on HTTPS port 9444.

```bash
# First setup prompts for the two passwords.
basaltw setup agent_vm 192.0.2.21 agent --codex --ssl \
  --web-panel --web-panel-password --approval-panel --approval-panel-password

# Replay on the same VM with both installed passwords.
basaltw setup agent_vm 192.0.2.21 agent --codex --ssl \
  --web-panel --approval-panel
```

A saved command using `--web-panel --privilege-broker --privilege-broker-password`
also enables both logins. The last flag is an alias for
`--approval-panel-password` and sets or replaces **only** the standalone
password. To keep both logins without prompting, replace the last two flags
together with `--approval-panel` and retain any custom port. Dropping only
the password flag would remove the standalone panel on an agent VM.
A patch that omits all approval options keeps the existing configuration.

## Change direct sudo access

Use `--no-sudo` with either panel or without approvals. Setup removes the
account from privileged groups, checks for remaining sudoers grants and
denies polkit authorization. Keep a working root SSH recovery path. End old
sessions after changing the account to discard previous group memberships.
Use this option with a non-root agent or runner VM operator. It conflicts
with `--nopasswd`, `--harden-agent` and `--harden-user`. On a new Proxmox VM,
cloud-init leaves the restricted account out of the sudo group from first boot.
Setup checks the selected panel logins before changing the operator account.

```bash
# Keep the existing panel settings and remove direct sudo.
basaltw patch 192.0.2.21 --no-sudo --dry-run
basaltw patch 192.0.2.21 --no-sudo

# Restore password-required sudo and previously removed groups.
basaltw patch 192.0.2.21 --sudo
```

Older configurations that removed sudo through `--privilege-broker` or
`--approval-panel` retain that restriction. The controller includes
`--no-sudo` in reconstructed commands. Setup also checks the same account's
last applied settings and managed polkit rule on the VM when replaying from
a different controller. That controller saves the inherited restriction for
future rebuilds. An offline dry run can only check the controller's own records.

**Add `--no-sudo` to saved shell commands for rebuilding a restricted VM.**
A fresh machine and controller have no record of a previous restriction.

Removing a panel, disabling approvals or omitting `--no-sudo` on a rerun
keeps the restriction. Use `--sudo` once to restore direct access. A failed
restore keeps the controller's saved restriction. Retry with `--sudo` after
correcting the failure. Setup does not save that authorization for future
replays. `--no-nopasswd` only removes a managed passwordless rule.

The managed polkit rule belongs to one VM operator. Use `basaltw user rename`
for a supported account rename so the rule follows that account. Setup refuses
to replace a modified rule or transfer it to an unrelated account. If a rename
stops between the login change and the rule update, use the administrator
account to resume the rename before signing in with the new name.

For a lighter agent VM without the web panel, install the standalone HTTPS panel
below. It has its own password and service identity and requires neither Nginx
nor dashboard/agent-browser components.

The agent can request an exact command and argument vector for one-time root
execution. The approval page shows every argument; shell strings, environment
assignments, stdin, and command prefixes are not accepted. VM reboot and exact
administrator-registered service restarts remain available as structured actions.

## Request software for a Debian agent

For a recurring tool, request a saved setup flag when available. Use a saved
Debian package for other tools. The broker supports the package-only setup
flags `jupyterlab`, `av-tools` and `gl-tools` on Debian agent profiles.
Choose one flag or one package per request. Run these commands on the agent.

```bash
basaltw agent software plan --flag jupyterlab --json
basaltw agent software request --flag jupyterlab --reason "Run notebooks for recurring data analysis" --json
basaltw agent software request --apt shellcheck --reason "Lint deployment scripts on this host" --review-window 2d --json
basaltw agent privilege wait REQUEST_ID --until decision --timeout 2d --json
```

The request returns its ID and review URL immediately after planning. Pass the
URL to the operator and continue independent work. The approval shows the
target selection, upgrades, download size, disk change and a digest. The plan
command lists the requested packages in `selected_packages`, including those
already installed, and every proposed change in `packages`. Both lists include
versions, sources and archive hashes. Compare the plan's `digest` with the
package digest on the approval page. The worker checks the installed versions
against both lists before reporting success. APT uses the configured, trusted
Debian indexes. For Debian cloud images using
`mirror+file`, the plan shows the resolved Debian URL. The list must be a
protected file in `/etc/apt/mirrors` with one official Debian archive or
security URL. A blank site without a verified mirror remains ineligible.
A changed source or transaction requires fresh
review. Approved packages can run maintainer scripts and start services.
Software installs default to a one-hour execution budget, capped by policy.
Use `--runtime 30m` or `--runtime 2h` to request a different budget.

On the controller with the host's saved setup and enrolled root SSH identity,
run the following once to collect current approvals. Add `--watch` to keep
collecting them as they arrive. The watcher checks every 15 seconds and backs
off on SSH outages. Use the workspace that owns the host's rebuild record.

```bash
basaltw agent software sync vm.example --watch
```

Saved requests wait in `awaiting_controller` until synchronization or expiry.
The controller merges just the approved selection into the current setup,
then releases the installation. Rerunning sync after an interrupted save is
safe. Use `agent privilege status REQUEST_ID --json` to check
`saved_for_rebuild` and `applied` separately. On installation failure the
controller retains the approved declaration. Inspect the package manager and
target receipt before requesting further changes. A rebuild uses versions
available from its configured repositories at rebuild time.

For a host package needed only for one task, add `--temporary` to the request.
If it is already installed, the command reports `already_installed`. Installing
a missing package requires approval and can install dependencies. It skips the controller
and leaves the installed packages on the running host until removed or rebuilt.

Use `basaltw agent privilege list --json` to recover a lost ID or check a
submission whose reply was interrupted. It lists up to 20 of the requesting
account's active and recent requests, with active requests first.

## Set up the standalone approval panel

Run this from the trusted controller:

```bash
basaltw patch 192.168.1.50 agent \
  --approval-panel \
  --approval-panel-password
```

The password flag prompts privately. Pick a 16–256 character password that is
different from the Linux, Git, T3, and web-panel passwords. Only a salted hash
is uploaded; saved configuration and reconstructed setup commands omit it.

Either standalone password flag selects the panel on port 9444 by default.
A password-only patch keeps an existing standalone port. An explicit
`--approval-panel PORT` overrides it. A dry run reports the selected listener
and password change without prompting. To use this panel alongside the main
web panel, see [Keep both approval logins](#keep-both-approval-logins).

The approval page uses the managed VM host and HTTPS port 9444. If setup uses an
IPv4 address with a CIDR prefix, the approval origin uses that address and drops
the prefix. Use
`--approval-panel PORT` to choose another port above 1023, outside the shared
gateway's 8443–8999 range. Restrict the VM with `--lan-access` or
`--access-source`, and enroll the VM CA on the device that will approve
requests; see [Client CA trust](../services/client-ca-trust.md).

The standalone panel is available on VM `agent_vm_lite`, `agent_vm`, `agent_code_vm`, `agent_workstation`
and `server_github_runner` setups. Runner hosts grant request access to the
non-root setup/panel operator, never the dedicated build account. It cannot coexist with `--nopasswd`,
`--harden-agent`, or `--harden-user`. Add `--no-sudo` to remove direct sudo
independently of the listener.

## Request and approve an action

The agent runs one of these commands:

```bash
basaltw agent privilege request system.reboot \
  --reason "Apply the installed kernel update" --json

basaltw agent privilege request service.restart --unit example.service \
  --reason "Restart the reviewed service" --json

basaltw agent privilege wait REQUEST_ID --timeout 3600 --json

# Request an exact command, without a shell or a leading sudo.
basaltw agent privilege request command.run \
  --reason "Refresh package metadata" --command /usr/bin/apt-get update
```

The request returns a `review_url`. Open it on your own device, sign in with
the main panel login or the standalone panel's separate password, check the machine identity, requester UID,
parameters, effects, and expiry. Tick the box and choose **Approve once**, or
choose **Deny**.
Treat the agent's explanation as untrusted. The root broker performs one
approved attempt automatically.

New installations give the operator 24 hours to decide. A request can use
`--review-window 2d` and a command can use `--runtime 30m`. Put both options
before `--command`. Seconds and the suffixes `s`, `m`, `h` and `d` are accepted.
The administrator controls the default with `ttl_seconds` and the ceiling with
`max_review_seconds` (seven days on new installs). An older policy without
a ceiling uses its existing review window as the ceiling.

Submission returns immediately. Keep the request ID and continue independent
work. Run `basaltw agent privilege wait REQUEST_ID --until decision --timeout 2d --json`
as a background command to receive the decision, or omit `--until decision` to
wait for the execution result. Brief connection failures are retried within
the local budget. A wait that expires returns exit 124 and the same ID, ready
to reattach. The review deadline stays in effect. A changed policy invalidates
a request. An interrupted execution is marked uncertain and requires inspection.
Check status before submitting a replacement request. A reboot reported as
`dispatched` is not proof that the VM returned.

For a refresh or another long Admin-screen job, inspect existing work without
requesting an action:

```bash
basaltw agent privilege admin-status --json
```

This returns owned request IDs, maintenance unit state, and the latest job's
fixed stage, command index, failure category and correlated setup context.
Exit zero means the query succeeded. In JSON, read `latest.status` for the
job outcome and `latest.exit_code` for its recorded process result. A failed
or interrupted job can appear in a successful query. The command exits
nonzero when it cannot read the maintenance service status.
Missing fields from older brokers remain unknown. A source activation receipt
does not prove setup success or that services loaded that revision. Preserve
recovery evidence and diagnose before another approved refresh; this command
never replays, approves, cancels or stops work.

## Run and monitor an approved script

Submit the script itself so the approver can read the exact text and match its
SHA-256 hash. The interpreter defaults to `/bin/bash`. You can also select
`/bin/sh` or `/usr/bin/python3`. Use `--script-file -` to read from standard
input. The script must be UTF-8 with LF line endings. The script limit is
12 KiB and the encoded review must also fit the broker's 16 KiB message limit.

```bash
basaltw agent privilege request script.run \
  --script-file ./archive-check.sh --runtime 30m \
  --reason 'Check the nightly archive and report its status' --json
```

Scripts and commands run once in a supervised root service with host filesystem,
device and network access. Review referenced programs and files as well as the
submitted text. The default runtime is 15 minutes, with a policy-controlled
range from one second to six hours. The job starts from `/` with a fixed
environment, closed standard input, a 1 GiB memory limit and a 128-task limit.
Accepted jobs can run across broker and panel restarts.

Both approval panels show job status, exit code and combined stdout and stderr.
Open **View output** for the latest log and use the paging links to read earlier
output. **Download log** provides a text snapshot of the output at download time.
The log streams its first 2 MiB while running and saves the final 256 KiB
afterward if the output exceeded the live limit. The log and download render
text with terminal control sequences removed. Job artifacts are kept for up to
30 days, with up to 40 finished job directories retained. Request history and
result metadata remain available after log cleanup.

The script can overwrite the file named in `BASALTWATER_STATUS_FILE` with a
short progress or result summary. For example:

```bash
printf '%s\n' 'Checked 24 archives. All checks passed.' > "$BASALTWATER_STATUS_FILE"
```

By default, only the approval pages show output and summaries. Add
`--share-output` to the original request if the requester should see them.
The approver sees this choice before deciding. Keep secrets out of script text,
output and summaries.

```bash
basaltw agent privilege status REQUEST_ID --json
basaltw agent privilege wait REQUEST_ID --until completion
basaltw agent privilege logs REQUEST_ID --follow
basaltw agent privilege stop REQUEST_ID --json
```

Use **Stop job** on either approval panel or `stop` from the owning account
to request termination. Stopping can leave partial changes. Check for the
final result before submitting another request. If a result is overdue, the
broker keeps tracking the job until it has a result or confirms the service has
ended. `wait` observes completion and exits unsuccessfully for a failed, stopped
or uncertain job. `logs --follow` resumes through brief broker outages and exits
with status 124 if its local wait budget expires. Use the reported byte offset
with `--offset` to resume from the last read. Use
`basaltw agent privilege list --page 1` for older requests.

## Withdraw a request before execution

When an action is no longer needed, withdraw your own request without an
operator approval:

```bash
basaltw agent privilege cancel REQUEST_ID --json
```

Cancellation prevents a pending or approved request from executing if the
worker has not claimed it yet. It is recorded as `cancelled` in the audit
history and cannot be approved again. Repeating cancellation is safe; already
expired, denied, or invalidated requests retain their existing state. The
command rejects a request whose execution was claimed, including one that has
finished; it cannot stop a running action or undo its effects. `wait` exits
unsuccessfully for a cancelled action, while `cancel` succeeds for a cancelled
or already closed, unexecuted request. Setup must refresh both the CLI and the
broker before using this command on an existing VM.

When the [web panel](../services/web-panel.md) is installed, **Admin
controls → Requests** lists this account's recent requests from task
follow-ups, terminal agents and Admin controls. It shows status, approval expiry,
safe execution results, cancellation for unclaimed work, and links to review
the exact actions. Both panels list pending, approved and executing requests
before recent closed requests, so completed work cannot hide an active review.
Use **Refresh status** after an action finishes. Command
arguments and agent explanations appear on the exact-action review page.
Follow-up restart prerequisites use registered service rules when available.
Otherwise they request one-time command approval for the exact `systemctl`
restart arguments; the portal still requires your decision and no service
allowlist entry is created. The panel verifies the successful receipt's exact
operation and arguments before launching the task.
Main-panel decisions pass through an isolated approval service; the ordinary
panel process has no decision-socket access. The panel login and browser origin
are trusted to approve actions. Keep that login out of agent-controlled browsers
and tools. The standalone panel retains its independent credential and origin,
including when both panels are installed. Request links prefer the main panel
when it is present; either review surface can decide the same pending request.

Integrated approval pages use the main panel's navigation, including configured
agent and publishing tools. Setup publishes these non-secret selections in the
panel manifest so the isolated service does not need access to the operator's
home directory. Rerun setup to publish missing selections on older installations.

The panel’s [Shares & Data recovery controls](../services/shares-data-findings.md)
submit reviewed scrub actions to the [local recovery service](privilege-broker-panel-and-storage.md#shares--data-recovery-operations).
The broker retains its decision rules for existing `data.run` requests.
Share, Samba account and routine changes continue to use broker approval.

## Rotate or remove it

```bash
# Prompt for and set a new approval password.
basaltw patch 192.168.1.50 agent --approval-panel-password

# Remove only the standalone listener and its credential.
basaltw patch 192.168.1.50 agent --no-approval-panel

# Stop the services and remove approval authority.
basaltw patch 192.168.1.50 agent --no-privilege-broker
```

Omitting these flags preserves the feature and current standalone password.
`--privilege-broker-password` remains an alias for `--approval-panel-password`.
Removing the standalone panel retains integrated approvals when the main panel
is installed; removing the main panel retains an explicitly selected standalone
panel. Removing the last surface stops the approval engine. Rotation
expires outstanding approvals. Disabling removes the managed services and
credentials. It keeps the account policy, including any `--no-sudo` polkit
rule, and retains audit history for review.

## Administrator reference

Administrators who register restartable services, inspect audit records, or
need the detailed security contract should use the [privilege broker
reference](privilege-broker-reference.md). Keep root SSH as the recovery
channel; the approval page has no password-recovery flow.

# Stored secrets

Keep logins, tokens, SSH keys and SSH certificate authorities on the machine
that runs the [privilege broker](privilege-approvals.md). Agents can see what
exists and what it is for. They use your secrets only as you allow, and save
and reuse their own without asking.

Root owns the store, so the agent account cannot read its files. You manage it
in the web panel under **Secrets**, with the panel login you already use.

## Before you start

- Set up the panel [with HTTPS and approvals](privilege-approvals.md). The
  Secrets page and access requests need `--ssl`.
- The default Debian agent account can request protected access with
  password-required sudo. Keep the password private and use a separate
  terminal for administration. Sudo can remember a recent authentication.
  This setup assumes the agent cannot use that authentication or obtain
  the password. Every protected grant still needs your approval.
- Passwordless sudo, even for one command, and other privileged groups such
  as `docker` block grants. The broker also refuses grants when it cannot
  [verify the sudo policy](privilege-broker-policy.md#stored-secrets).
- To remove direct sudo on an agent VM, use
  [`--web-panel --ssl --privilege-broker`](privilege-approvals.md#use-only-the-web-panel-on-an-agent-vm).
  Choose this when the agent shares your terminal or you cannot keep
  administrative access separate.

## Choose a level

| Level | An agent can use it | Longest access |
| --- | --- | --- |
| Open | Without asking | No limit |
| Guarded | After you approve it, alone or with its group | 7 days |
| Strict | After you approve it each time, never through a group | 1 hour; each field once |
| Private | Never, and agents cannot see that it exists | None |

Your secrets start as guarded, or at their group's starting level. Secrets that
agents save start as open. You can shorten the longest access of one secret and
give any secret an expiry date. Expired secrets are archived.

Agents see names, descriptions, usernames, addresses and hosts of all but
private secrets. Private notes and one-time code seeds are part of the secret.

The page marks each level with three columns. The more are raised, the more
stands between an agent and the value.

## Add, import and export

**Secrets** starts with requests that wait for you and the access agents have
now. Below them it lists what is stored by group. Search, or filter by group and
level.

- **Add a secret** takes a login, a value or token, an SSH key or an SSH
  certificate authority. It can generate passwords and keys.
- **Groups** creates a category such as `example-lab`, so one approval can cover
  everything in it.
- **Import** reads a backup from this page, a CSV file from a browser or password
  manager, or `NAME=value` lines. It shows what would be added before saving.
- **Export** downloads an encrypted backup or a plain CSV file for a password
  manager. A backup also opens with `gpg --decrypt`. Nobody can recover its
  passphrase.
- **Use log** shows who used what and when. Select a name to follow one secret.

Use **Show value** in the list to view, copy or download a stored value and to
get the current one-time code. **Hide** returns to the same list and filters.
The page hides the value automatically after two minutes. Select the secret's
name to see who used it, to edit or archive it, or to restore a previous value
within 30 days.

A controller with root SSH can do the same:

```bash
basaltw secrets list vm.example
basaltw secrets set vm.example example/registry-token --description "Example registry"
basaltw secrets import vm.example passwords.csv --group example-lab
basaltw secrets export vm.example --output example-backup.gpg
```

`set` asks for the value, or takes `--file PATH` or `--generate`. Never put a
value in an argument.

## Approve access

An agent asks for one secret or a group and gives a reason, which nothing checks.
The review lists each secret, how long access lasts and whether the agent
receives the value or only uses a key. Secrets added or changed later are not
covered.

Access belongs to the T3 Code thread that asked and survives an agent restart.
Outside T3 Code it belongs to the agent or shell session and ends with it. It
also ends when you choose **End access** under **Secrets**, when it expires and
when the broker restarts, which includes setup reruns and reboots.

## Use secrets as an agent

Search first. Another thread may have saved what you need, and saving again
leaves copies that go stale.

```bash
basaltw agent secrets find registry
basaltw agent secrets exec --env TOKEN=example/registry-token --reason "Publish the example package" -- ./publish.sh
basaltw agent secrets exec --ssh example-lab/admin-key -- ssh admin@vm.example
```

`exec` gives the values to one command and prints none of them. With `--reason`
it asks for missing access and waits for the decision. Repeat `--env` for more
values. Use `ENV=NAME:FIELD` for another field, such as `username` or `totp`,
which returns the current one-time code. `ENV=@NAME` puts the value in a private
temporary file and sets `ENV` to its path. `--ssh` provides an agent socket that
signs with the key, so the key itself stays in the store.

For longer work, ask for a group once:

```bash
basaltw agent secrets request --group example-lab --duration 8h --reason "Upgrade the example lab"
basaltw agent secrets grants
basaltw agent secrets release
```

Add `--wait 30m` to wait for the decision, or pass the review URL on and
continue other work. `--account` asks for every thread of the account, for
scheduled tasks.

An SSH certificate authority signs a public key for a limited time. Hosts trust
it through `TrustedUserCAKeys`:

```bash
basaltw agent secrets certify example-lab/ca --key ~/.ssh/id_ed25519.pub --duration 1h
```

## Save secrets as an agent

Save each credential you create under `agent/`. This needs no approval.

```bash
basaltw agent secrets save agent/example/db-password --generate --description "Example application database"
basaltw agent secrets save agent/example/token --file token.txt --move --description "Example API token"
```

- `--file -` reads standard input and `--move` deletes the file afterwards.
- Every thread can use an open secret. `--level guarded` limits it to the thread
  that saved it until you approve others.
- `--expires 30d` sets a lifetime. `--session` archives it 12 hours after the
  thread's last process ends, or 5 minutes outside T3 Code.
- While a thread has access to a group, what it saves joins that group. Pass
  `--no-group` to keep it separate.
- `--replace` changes an existing value.

When only the user has a value, T3 Code's `request_secret` card with
`delivery: "file"` keeps it out of the conversation. Save the file it returns
with `--move`, which makes the secret guarded by default. You can also send a
value yourself with `/secret` in the T3 Code composer. T3 Code keeps such values
for about 24 hours, so ask the agent to save one that is needed for longer.

Archive what is no longer used:

```bash
basaltw agent secrets cleanup
basaltw agent secrets archive agent/example/db-password --reason "Example database removed"
```

`cleanup` lists secrets that are unused for 90 days or look like duplicates. It
never tries one. `archive --propose` asks you to archive secrets the agent
cannot. Archived agent secrets can be restored for 90 days and are then deleted.
Your own are never deleted automatically. Archiving does not disable the account
or token where it was issued.

## What this does not protect

- Threads share one account. Separate access keeps cooperating threads apart but
  does not stop a hostile one. Use a separate machine or account for that.
- A value an agent has read can be copied. Ending access stops new use and closes
  key sockets, but does not undo what was done.
- Root on the machine, on its hypervisor or in its backups can read every secret.
  An approved root command is root too.
- Anyone with the panel password can approve and read everything. Do not type it
  on a desktop that agents control.

## Storage, limits and recovery

Each secret is a root-only file under
`/var/lib/basaltwater-privilege-broker/secrets`. Values are not encrypted on
disk. Setup reruns and turning approvals off keep the store. A rebuilt machine
starts empty, so export a backup first.

A secret holds up to 8 KiB. The store holds up to 2,000, of which agents can
save 500. One request covers up to 40, and eight SSH keys can be in use at once.

### Delegating work with fewer privileges

For an ordinary handoff, save sensitive values with `--level guarded`, keep
grants short and avoid grants covering all threads. To let only specific T3
threads call the store, have the administrator set `secret_threads` in the
[broker policy](privilege-broker-policy.md#policy-and-allowlists) before starting
the delegated work. Check access with a metadata lookup from each thread.
Unlisted threads lose even open reads and replacements. The default stays
unchanged if the field is absent.

Setting `"secrets": "deny"` blocks all new requester calls including reads,
writes and searches. Owner administration remains available. A policy change
cannot recall a copied value or end an existing SSH agent lease. Revoke
grants, end active sessions and rotate exposed credentials separately. Processes
under the same Unix account can imitate another thread. Use separate accounts
or VMs for untrusted workloads.

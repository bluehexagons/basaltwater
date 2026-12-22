# Brokered secret store

Status: phase 1 is implemented and checked against real Nginx in Chromium and
Firefox. Next action: build phase 2.

## Outcome

An agent can see which credentials exist and what they are for. It saves and
reuses its own without approval, and uses the owner's only as the owner allows,
one at a time or as a group. The owner manages both from the web panel. The
broker holds values in files the requesting account cannot read.

This is a general store on the machine that runs the privilege broker, for
logins, tokens, private keys and certificate authorities. It is not a sync
service, and it does not replace
[runtime bindings](../services/runtime-bindings.md) or controller-side
[workspace credentials](../agents/credentials.md).

## Approvals in the web panel

Secret requests and the Secrets page use the
[privilege approval](../agents/privilege-approvals.md) queue, pages and panel
login, behind the [approval page protections](../agents/privilege-broker-policy.md#trust-boundaries).
The standalone listener keeps working on machines without the panel. Secrets
need the HTTPS panel, because those protections do.

The requester also needs no path to root: no sudo and no root-equivalent group.
Integrated approvals leave sudo as it was, so the broker checks before each
grant and refuses otherwise.

## Entries and levels

| Field | Content |
| --- | --- |
| `name` | Path-like identifier, such as `example/registry-token`; `agent/` is for agents |
| `group` | Optional category, such as `example-lab`, with a description |
| `kind` | `login`, `value`, `ssh-key` or `ssh-ca` |
| `description`, `attributes` | Listed to agents: URL, username, hosts, project |
| Secret part | A login's password, TOTP seed and notes; a value of up to 8 KiB; or a private key |
| `level`, `no-reveal` | Who may use it, and whether it can be read at all |
| `expires`, `used`, `version` | Lifetime, last use and change count |

| Level | An agent may use it | Longest grant |
| --- | --- | --- |
| `open` | Without asking; logged | None needed |
| `guarded` | After approval, alone or through its group | 7 days |
| `strict` | After separate approval each time, never through a group | 1 hour |
| `private` | Never; hidden from agents | None |

The owner's entries start as `guarded`, agents' as `open`, and a group sets the
starting level of new members. The owner can change a level or shorten its
limit. An agent picks `open` or `guarded` for what it saves and can raise it
but never lower it.

| Use | Kind | Requester receives |
| --- | --- | --- |
| `certify` | `ssh-ca` | A short-lived certificate for a public key it supplies |
| `sign` | `ssh-key` | A time-limited agent socket that signs but cannot export |
| `run` | `login`, `value` | Output of an exact reviewed command that receives the value |
| `read` | `login`, `value` | The value |

Prefer uses in that order: `read` hands over something that lasts. `no-reveal`
bars it, and the owner's private keys never allow it.

## Lifetimes

- **Access:** a request names a duration up to the level's limit, 8 hours by
  default.
- **The secret:** kept until removed (default), until a date
  (`--expires 30d`), or until the saving thread ends (`--session`). An expired
  secret is refused and archived. The Secrets page warns a week ahead.

## Agent-stored secrets

Agents save what they create under `agent/`, without approval:

```bash
basaltw agent secrets save agent/example/db-password --generate \
  --description "Application database password"
basaltw agent secrets exec DB_PASSWORD=agent/example/db-password -- ./create-db.sh
basaltw agent secrets find database --json
```

- Every thread of the account can find, use and replace `open` ones, private
  keys included. A `guarded` one needs a grant, except for the thread that saved
  it. Each use is logged.
- Values come from standard input, a file or `--generate`, never an argument.
- A description is required. URL, host and username are optional, and the CLI
  records the project name.
- Saving over a name needs `--replace`. Replaced values can be restored for 30
  days.
- Agents cannot change anything outside `agent/`. The owner can edit, delete or
  take over an entry, which moves it out of `agent/`.
- **Gated systems:** while a thread holds a group grant, what it saves joins
  that group at the group's level unless it passes `--no-group`; with several
  grants it names one.
- Count, size and rate are capped, since the broker writes these as root.

`find` searches names and descriptive fields of the owner's and agents' entries,
never values. Current-project matches come first, with creator, last change,
last use and whether this thread can use each one now, must ask or cannot.
Installed agent guidance says to search before creating a credential or asking
for one, and to save what gets created.

## Grants

```bash
basaltw agent secrets request --group example-lab --duration 8h \
  --reason "Work on the lab"
basaltw agent secrets release
```

- A request names one entry or one group, a duration and a reason. The review
  lists every entry and use covered and marks those that reveal a value. The
  owner approves exactly that or denies it.
- A group grant covers the entries, versions and uses shown. Later additions and
  changes need a new request. It never covers `strict`, `private` or `run`.
- A grant belongs to the thread that asked. The broker walks from the socket
  peer to its agent process, records that process and its start time, and honors
  only its descendants. A request can instead ask for the whole account, for
  scripts and scheduled tasks. Confirm for each agent that two threads never
  share a process.
- A grant ends at expiry, on release or revocation, when its thread's process
  exits and on broker restart. Leases and certificates from it end no later.
- For a single entry, `read` is one redemption within 10 minutes; `sign` and
  `certify` last for the duration. Group grants permit repeated reads.

`exec` requests if needed, waits and passes the value to the child in its
environment (a private temporary file for multi-line values) without printing
it. `get NAME --output FILE` writes a private file. The child is still the
agent's code, so this keeps values out of transcripts, not out of reach.

## Archive and cleanup

Entries move from active to archived to purged. Archived ones are hidden from
`find` without `--archived`, cannot be used and can be restored.

```bash
basaltw agent secrets cleanup
basaltw agent secrets archive agent/example/db-password --reason "Database removed"
basaltw agent secrets restore agent/example/db-password
```

- The broker itself archives expired and ended-session entries, and purges
  archived `agent/` entries after 90 days. It never purges the owner's.
- `cleanup` lists candidates and why: unused for 90 days, same URL and username
  as a newer entry, or same value as another `open` entry. It judges from
  records and never tries a credential, which could trigger a login ban.
- Agents archive and restore `open` entries and ones their thread saved. For
  anything else they propose a batch that the owner approves once. Agents cannot
  purge.
- The Secrets page shows what was archived, by which thread and why.
- Run it on request or as a weekly agent task with installed guidance.

## T3 Code secret cards

When only the user has a value, the agent asks with T3 Code's `request_secret`
card and `delivery: "file"`, so it is typed privately and stays out of the
thread. Then it saves it:

```bash
basaltw agent secrets save agent/example/registry-token --file "$CARD_FILE" \
  --move --level guarded --description "Registry token from the owner"
```

- The card's reason says the value will be kept. Later threads find it instead
  of asking again.
- In T3 Code 0.1.17 the card file belongs to the agent account and lasts up to
  24 hours, so `--move` deletes it once saved. A card file defaults to
  `guarded`.
- The asking thread can read the value. For one no thread should see, the owner
  adds it on the Secrets page.
- A card never approves anything. T3 runs as the requester, so the broker cannot
  trust what it relays.

Later, with a T3 Code change: a Basaltwater provider beside the built-in
1Password one, so T3 settings and tools can use a stored entry without retyping.
It would resolve as the agent account, so it covers `open` entries only.

## Web panel

A **Secrets** page beside Privilege approvals, served by the approval service
under the protections above:

- Browse by group, level and state, see who holds access, end it and read the
  use log.
- Review what agents stored: edit, archive, restore, delete or take over. Flag
  an agent entry whose value matches one of the owner's.
- Add or edit through a form, upload a key, or generate a password or SSH key,
  with level and expiry.
- Import this store's export, `NAME=value` lines or browser and password-manager
  CSV. Preview names and conflicts before writing. Imported notes stay secret.
- Reveal or copy one value, or download a key.
- Export entries or a group as a passphrase-encrypted backup (GnuPG), or as
  plain CSV for a password manager after a warning.

Reveal and export take the same two steps as a decision and are logged. These
pages need new Nginx routes with larger form limits than approvals (2 KiB and
three fields today), export paged across 16 KiB broker messages and one hashed
script for copy buttons (approval pages run no script today).

A controller can do the same over root SSH, the path `agent software sync` uses,
with values on standard input:

```bash
basaltw secrets set vm.example example/registry-token --kind value
basaltw secrets export vm.example --output example-backup.gpg
```

## Broker changes

- `secret.grant` and proposed archive batches are queued requests whose plans
  record entries, versions and, for grants, uses, duration and holder. Reading,
  leasing and certifying under a grant, and everything an agent may do without
  one, are direct calls. `secret.run` is queued for each command.
- A changed or removed entry invalidates pending requests and drops out of live
  grants.
- `run` is a job like `command.run` under a transient unprivileged user, with the
  value supplied through systemd `LoadCredential=`. The executable and every file
  it names must be root-owned or shown in full at review. Output is private
  unless shared, and shared output has exact values redacted on a best-effort
  basis.
- Values travel base64-encoded in their own field, outside plans. They never
  enter the database, events, argv, logs or URLs. Broker and approval units
  disable core dumps.
- Secret requests get their own quota so they cannot block root requests. Direct
  calls have a rate limit.
- Use records go in a size-capped, rotated log. The request database is never
  pruned and is capped at 64 MiB, after which the broker can record nothing.
- Cap entries per group grant so a review fits one message, and cap leases apart
  from the four running jobs.

## SSH

`sign` loads the key into `ssh-agent` under a separate transient user, with a
lifetime. A filter gives only the holder a socket and forwards only list, sign
and session-bind messages; `ssh-agent` itself refuses other users. The client
uses `SSH_AUTH_SOCK` with the public key.

A `hosts` attribute adds `ssh-add -h` destination constraints and needs pinned
host keys stored with the entry. With OpenSSH 10.0, a constrained key refused to
sign for a client that skipped session binding (local check, 2026-12-21). Test
against a hostile client before relying on this.

`certify` uses `ssh-keygen -s` with the entry's allowed principals and lifetime.
Hosts must trust the authority through `TrustedUserCAKeys`. Prefer it for
managed hosts.

Ordinary setup SSH can use a leased agent. Strict build transports set
`IdentityAgent=none` and keep their own key files.

## Temporary credentials

Design for them now; build providers after the store is in use. Entries already
carry an expiry and a session lifetime. Each grant records its holder, expiry and
any cleanup it owes; cleanup survives restart, is retried and shows failures on
the Secrets page.

Later: providers that create an account or token for a grant and remove it when
the grant ends. Each needs a stored administrator credential, root code that
talks to that system and a sweep for leftovers. Set an expiry on the target too
where it offers one, so a lost machine leaves nothing live. `certify` is the
first temporary credential and needs no cleanup.

## Storage

One atomically written file per entry in a root-only directory under broker
state. Values are plaintext at rest, like other Basaltwater credential files; a
key on the same disk would add little. VM snapshots and backups include them.
Disabling the broker keeps the store. A rebuilt machine starts empty, so export
before rebuilding.

## Limits

- Thread scoping separates cooperating threads. It is not a boundary against a
  hostile one, which shares the account, its files and the instructions other
  threads load. That needs a separate account or VM.
- A value once read can be copied, including into session records or `agent/`.
- One tricked thread can use every `open` entry. Threads wrote their values and
  descriptions, so treat them as data and check a URL before sending anything to
  it.
- Ending a grant does not undo changes made meanwhile, such as added SSH keys or
  accounts, or close open SSH connections.
- Archiving or purging removes only the store's copy. The account or token stays
  valid where it was issued, and a purged value is gone.
- Root on the machine holding the store, or on its hypervisor, reaches every
  entry. So does an approved root command or script.
- The page protections stop scripts, not someone who knows the panel password: a
  thread that learns it can approve from anywhere. Keep it out of pages, chat and
  the shared desktop, and do not sign in from there.
- When a controller runs under the requester's account, its workspace credentials
  and SSH keys stay readable until they move into the store.

## Phases

| Phase | Delivers |
| --- | --- |
| 1 | Approval page protections, which root approvals also need (done) |
| 2 | Store, Secrets page with entry, import and export, controller commands; `open` agent secrets with `save`, `find`, `exec`, `get`; lifetimes, archive and cleanup |
| 3 | Grants for `guarded` and `strict` entries and groups, archive proposals, T3 card saving |
| 4 | `sign` leases |
| 5 | `certify` and `run` |
| Later | Temporary-credential providers, T3 secret provider, passkey confirmation, setup resolving from the store, [runtime values](deploy-secrets.md), external sources such as a password manager or OpenBao behind the same entry |

## Acceptance

- On a real panel in more than one browser, with the panel process replaced by a
  hostile one, no approval or secret page can be read or decided.
- Mocked tests cover validation, levels, invalidation, expiry, single
  redemption, holder and group checks, purge timing, quotas, log rotation,
  import parsing and absence of values from the database, events, argv, logs,
  errors and search results.
- Agents cannot write outside `agent/`, overwrite without `--replace`, lower a
  level or purge. Replaced and archived values restore.
- On a disposable VM: the requester cannot read the store; a process outside the
  holder thread is refused; a lease ends on expiry, stop, thread exit and entry
  change; an export restores onto a fresh machine; an account with sudo or a
  root-equivalent group is refused; setup reruns and broker removal keep the
  store.

## Open decisions

| Question | Recommendation |
| --- | --- |
| May a grant outlive its thread's process? | No; revisit if approving again is disruptive |
| Purge archived agent entries after 90 days? | Yes |

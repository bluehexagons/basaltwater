# Controller setup history

## Automatic retention

`lib.builds.setup_retention.retire_attempts` keeps a target's three newest
attempts complete for up to seven days. It removes the sources, bundles and
extracted trees of every older attempt and renames the attempt to
`archived-ATTEMPT_ID`. Prepared requests, receipts, failure records and storage
observations stay. The rule covers completed attempts and failed ones that a
retry replaced. It contacts no builder or target.

It runs in two places, always while holding the target's setup journal lock:

- `--build-on` setup applies it before preparing each new attempt, including a
  retry that replaces an attempt. The freed space counts toward that attempt's
  capacity check.
- Daily [user cache maintenance](../../operations/maintenance-state.md) applies it
  to every target in the account's default workspace, `~/.config/basaltwater`.
  On CachyOS it runs with the optional
  [weekly cleanup](../../workstations/cachyos-profile-reference.md#optional-weekly-cleanup).
  It defers a target whose setup is running or whose journal is unreadable.
  Setup is the only automatic pass for a workspace selected another way.

The attempt named by an unfinished `setup.json` is never touched. Recovery opens
only that attempt, so no command can resume the others.

Some attempts are archived whole. A missing `prepared.json` can mean that a
source process outlived its preparation, so those files are kept. Links, mounts
and files of another owner inside a payload also stop its removal. Setup reports
how many attempts it kept whole.

The 32-attempt limit remains as a safeguard. Setup refuses only when that many
attempts remain after this pass, and names the directory to check.

## Archive one completed attempt by hand

`lib.builds.setup_history` archives one completed controller attempt without
deleting its sources, artifacts or receipts. Use it to keep an attempt complete
for longer than automatic retention would, since that never changes an existing
archive. It does not free disk space or builder/target record slots, and takes
no remote action. The separate [completed payload collector](../../services/build-operations.md#collect-completed-controller-payloads)
reclaims bulky proven-completed payloads using a revision and durable retirement
marker while preserving metadata checked here. Archived payload paths remain
historical identities and cannot be replayed automatically.

After the final profile reports success, controller setup writes a private,
durable `profile-success.json` in the attempt before clearing its setup guard.
It contains the exact setup operation and context, including prepared-input
digest and acknowledged release identities. Failure to persist it retains the
setup guard even though the profile may already have succeeded remotely.

Inspect the original host journal and attempt ID from the completed setup:

```bash
python3 -B -m lib.builds.setup_history \
  --journal /absolute/workspace/build-setups/HOST-HASH/setup.json \
  --attempt ATTEMPT_ID
```

Review the bounded JSON identities and copy its `revision` into an explicit
archive request:

```bash
python3 -B -m lib.builds.setup_history \
  --journal /absolute/workspace/build-setups/HOST-HASH/setup.json \
  --attempt ATTEMPT_ID --archive --expected-revision SHA256
```

The startup `-B` flag prevents import-time bytecode writes. Inspection creates
no files, locks or directories. Read access may update atime. Both operations
require existing private evidence and idle setup/delivery locks. Archive discovers
the normalized controller resource (case-insensitive host without a final dot),
then revalidates under resource, setup and delivery
ownership in that order before mutation. Any unfinished setup guard,
even for another attempt, or unfinished delivery guard refuses maintenance.
Missing locks, unsafe ancestry, links, foreign ownership, non-private metadata,
conflicting destination state, malformed or inconsistent evidence, and stale
revisions refuse. No guard is cleared or repaired.

Validation shares the offline recovery inspector's protected descriptor graph,
strict parsers and request/application checks. It checks at most 16 applications,
32 MiB prepared metadata, 1 MiB per operation document and a 64 KiB delivery
receipt. Final setup success, prepared digest, successful completed delivery,
per-application acknowledgements and expected releases must agree. It reads no
source, bundle, extracted payload, credentials or log. Payload contents remain
`unverified` and remote state remains `unobserved`: a historical success never
proves current target state or authorizes deployment replay.

Archive renames the owned attempt directory to `archived-ATTEMPT_ID` in the same
host directory and syncs publication. It preserves file bytes, modes, inodes,
request IDs, idempotency keys and release generations. Only that explicit name
form is excluded from the active attempt count. Attempts archived by hand still
consume disk and need ordinary backup/storage planning. No archive deletion or
offload command is provided.

Original absolute paths inside metadata are preserved as historical identities;
they are not rewritten into replayable paths. Inspect an archive using the same
original journal path and attempt ID. An identical archive request is safe to
repeat after a lost reply or directory-sync failure: it validates the same
revision and finishes sync without replacing evidence or deploying anything.
If both active and archive names exist, maintenance refuses instead of choosing
or overwriting one. Cooperating controller operations are excluded; this does
not defend against an uncoordinated privileged or same-UID writer.

Older attempts without a success receipt qualify only when the host's still
retained last result proves that exact attempt succeeded. Archiving first saves
that proof privately in the attempt before moving it, so later result rotation
does not erase the proof. This command refuses failed or unproven attempts;
automatic retention archives those without treating them as completed.

The API `maintain_completed_setup(journal_path, attempt_id, *,
expected_revision=None)` inspects by default and archives only with an exact
revision. Its report contains identities, revision and archive status, without
paths, commands or environment values. Fixed refusal codes are `busy`,
`unfinished_operation`, `revision_changed`, `invalid_evidence` or `unavailable`.
The CLI exits 0 for a report and 2 for a bounded JSON refusal; invalid arguments
and missing `-B` have their own fixed codes.

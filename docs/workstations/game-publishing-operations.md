# Game publishing operations

Start with [Game publishing](game-publishing.md) for setup and the usual panel
workflow. Use this guide for CLI procedures, build handoffs, release writing,
limits, and recovery.

The implementation has mocked process/API and panel tests. Live provider login,
upload, beta API response schemas, and provider text rendering still need
qualification on operator-selected test destinations. No production game was
uploaded as part of development.

Coding agents can discover installed providers and workflow guidance with
`basaltw agent manifest --json`. This [read-only inventory](../agents/agent-environment.md)
does not inspect credentials or establish provider readiness.

## Tool installation and account recovery

On an existing Debian VM, add publishing tools with a patch:

```bash
basaltw patch VM_HOST publisher --publishing-tool butler --publishing-tool steamcmd --gh
```

The repeatable flag accepts `butler` and `steamcmd` on Debian profiles with a
non-root setup user. SteamCMD requires x86_64; ARM64 setup reports it skipped.
The existing `--godot-bundle publishing` remains available. Both selections
share `auto-update-godot.timer` and provider locks; a busy account defers its
tool update. A shared Butler update locks every registered publishing owner.
CachyOS keeps its existing package management; this management workflow has not
been qualified there.

Enable the [HTTPS web panel](../services/web-panel.md#install-and-sign-in), then select
**Publishing → Accounts**, then sign in to the storefront you plan to use. Use
**Refresh sign-in status** to fetch the latest prompt. Butler shows an itch.io
authorization link and accepts the final localhost callback URL in a private
input. SteamCMD accepts the account name,
then password/Steam Guard challenges. Responses go directly to the native
process's input and are not saved. Unknown prompts require a VM terminal;
sessions expire after 15 minutes. HTTP and root-profile panels show information
without authentication or mutation forms.

SSH fallback, as the same non-root VM account:

```bash
basaltw publish auth login butler
basaltw publish auth login steamcmd --username BUILD_ACCOUNT
basaltw publish status --json
```

Authentication commands require an interactive terminal. There are no password
or token command-line arguments. An existing credential file is shown as
present-unverified. A zero exit from native login must also leave the expected
local session file, and is still labelled present-unverified; it is not proof
that the provider accepted the login or a fresh account check.
Actual uploads revalidate the session and never wait for interactive input.
Use a provider-side build account with the needed application permissions.

Under **Remove saved session**, **Remove local session** pauses that provider's
upload jobs and erases known local native credentials. Steam removal also
removes the optional beta API key.
It refuses a busy provider; cancel or finish its work first. This does not revoke
remote tokens, website sessions, or credentials in other native installations.
Revoke access on [itch.io](https://itch.io/user/settings/api-keys) or
[Steamworks](https://partner.steamgames.com/) when retiring a VM.

## Configure a project and completed builds

Language declarations live in the project's `basaltwater.json`:

```json
{
  "version": 1,
  "components": [],
  "publishing": {"languages": {"source": "en", "supported": ["en", "es"]}}
}
```

Absent language metadata defaults to English only. Other valid tags are accepted;
English and Spanish have structural tests initially. The declaration does not
claim that the game itself is localized. Older Basaltwater installations must be
upgraded before reading this additive version-1 extension. Create a minimal
game manifest with `basaltw manifest init --kind publishing`. Edit language
settings in the repository; the panel reads them without rewriting the file.

Under **Projects → Add a destination**, choose **Add itch.io destination** or
**Add Steam destination**. Enter an itch.io `owner/game:channel` or a Steam
AppID, DepotID and build account.
Each destination can accept a shared ZIP or an unpacked export. GitHub releases
can be configured alongside either source. A local checkout is optional. Without
one, release writing defaults to English and agent writing tasks require a
checkout. Equivalent local destination commands are:

```bash
basaltw publish project game-linux /home/agent/repos/game butler owner/game:linux
basaltw publish project game-steam /home/agent/repos/game steamcmd APP_ID \
  --depot DEPOT_ID --username BUILD_ACCOUNT
```

For a new itch.io channel, enable **Create a new channel as hidden**
to have Butler create it hidden. Clear that option for subsequent uploads to
the same channel, whose visibility is managed on itch.io. Butler rejects a
hidden creation request for an existing channel.

Steam's first recipe maps one completed artifact to one depot. Additional depot
destinations create separate app builds; they do **not** compose a multi-depot
release. Projects needing an atomic multi-depot build should retain their native
SteamPipe workflow until a coordinated recipe is supported. No repository VDF,
shell hook, public version label, or public description is accepted.

### Import a GitHub release

Save the GitHub `owner/repo` on the destination. For a private repository, select
**Use the VM’s GitHub login** and save a repository-scoped GitHub token with
read access to Contents under the panel's GitHub account settings. GitHub CLI
must be installed to use that login.

From the destination card, enter the exact published release tag and ZIP asset
name, then select **Import GitHub release build**. The worker checks GitHub's
asset size and SHA-256 before extracting the archive. The tag becomes the
version and the asset identity is retained in history. Import supports
single-volume ZIPs up to 2 GiB with stored or deflated files. Preserve executable
permissions when packaging Linux builds. The archive layout becomes the build
layout, so put the game files at the desired distribution root. After the
import succeeds, review and approve it under **Prepared builds**.

### Import a shared build ZIP

Use one share directory per project and platform, such as
`/mnt/publishing-inbox/example-game/web`. Build on the all-in-one VM or any
other producer with write access to the share. Package the finished files at the
desired distribution root and preserve Unix executable bits for Linux builds.
Use a distinct filename for each build. ZIPs follow the same single-volume,
2 GiB compressed, stored/deflated limits as GitHub imports. Use regular files
and directories in the export, replacing symbolic links before packaging.

Once the ZIP is complete and closed, have the builder write its completion record.
For example, the builder can mount the writable view at `/mnt/build-exports`:

```bash
basaltw publish archive-complete /mnt/build-exports/example-game/web example-game-v1.2.3.zip v1.2.3
```

This hashes the ZIP and atomically updates `publishing-archive.json` in that
directory. Keep each ZIP you may want to publish or retry. An updated completion
record points new preparations to the next version. Previously prepared builds
keep their original name and SHA-256.

On the publishing VM, open **Publishing → Projects**, enter the publisher's path
under **Shared ZIP directory**, and save. Choose **Prepare latest shared ZIP**
or set a preparation schedule. The CLI equivalent is:

```bash
basaltw publish project example-web butler owner/game:web \
  --archive-root /mnt/publishing-inbox/example-game/web
basaltw publish prepare example-web
```

Preparation checks the ZIP and saves its inventory for review. When you approve
an upload, the worker fetches that exact ZIP and verifies it again before
invoking Butler or SteamCMD. The local working files are deleted once the
operation finishes. If the ZIP is missing or has changed, restore the exact ZIP
and approve again, or prepare the new version separately.

#### Package a build for handoff

In the [two-VM](game-publishing.md#two-vms-with-an-ssd-and-hdd-each) and
[three-VM](game-publishing.md#three-vms-with-shared-build-storage) setups, the
builder mounts `incoming_write` at `/mnt/build-exports`. Use a separate inbox
directory per version so the transfer can select one exact completion record.
Run this from the builder's project checkout after the game has exported
successfully to `exports/web`. Replace the version and path for your project.
Each build gets a new ZIP filename.

```bash
export_dir="$PWD/exports/web"
(
  cd /mnt/build-exports/. || exit 1
  if ! findmnt -rn -t cifs --mountpoint . > /dev/null; then
    echo "Mount the SMB inbox at /mnt/build-exports first" >&2
    exit 1
  fi
  stage="$PWD/example-game/web/v1.2.3"
  mkdir -p "$(dirname "$stage")" && mkdir "$stage" &&
    (cd "$export_dir" && zip -yr "$stage/example-game-v1.2.3.zip" .) &&
    basaltw publish archive-complete "$stage" example-game-v1.2.3.zip v1.2.3
)
```

If packaging was interrupted, check for `publishing-archive.json` in the
version's staging directory. An incomplete directory can be cleared and
packaged again once the original packaging process has stopped. If the record
exists, retry the handoff first. Use a fresh version for changed build contents.

For two VMs, continue with the [publisher's local handoff command](game-publishing.md#transfer-the-zip-to-the-publisher).

#### Hand off a build between the two shares

In the three-VM setup, the publisher mounts `builds_read` and the Samba/Git VM
owns both share directories.
Run the handoff from the controller over SSH as root on the Samba/Git VM.
Substitute the storage VM's address. `basaltw ssh` uses the saved guest identity.
The setup places the Basaltwater source under `/opt/basaltwater` and creates the
`smb_builds_read` group.

```bash
basaltw ssh 192.168.20.44 --username root -- \
  sh -ec 'cd /srv/release-data
    mountpoint -q . || { echo "Mount /srv/release-data first" >&2; exit 1; }
    exec python3 /opt/basaltwater/basaltwater.py publish archive-transfer \
      incoming/example-game/web/v1.2.3 builds/example-game/web --group smb_builds_read'
```

The transfer creates missing destination directories, verifies the ZIP against
its completion record, and grants the share group read access. It updates
`publishing-archive.json` only after the ZIP is in place. Repeating a transfer
reuses an identical ZIP and selects it for the next preparation. Only repeat
an older handoff if you want to select that version again. A filename collision
with different content leaves the previous record intact. If you supply your
own destination directories, give the share group permission to traverse them
and read the final directory.
Update older storage VMs to get `archive-transfer`.

The publisher's **Shared ZIP directory** is `/mnt/publishing-inbox/example-game/web`.
Run the handoff as a storage-side job if you want to automate it. Retain the
versioned ZIP on `builds_read` for approval and retries. Clear the redundant
inbox copy after verifying the prepared build. Build job execution and storefront
approval are separate steps.

### Import a completed local or builder export

Use the finished export from a local build or an all-in-one build VM. For a
separate VM, place the export and completion record on a directory mounted
read-only on the publisher, or transfer both to a staging directory there.
Point **Completed export directory** at that directory. [Build systems](../services/build-systems.md)
describes the builder host; the publisher consumes its completed files.

After the project's build and validation finish successfully, have the build
recipe declare its completed export. Keep the record outside the exported
directory. Select **Prepare completed build** on the destination or configure a
preparation schedule. The CLI equivalent is:

```bash
basaltw publish complete /home/agent/repos/game exports/linux internal-build-42
basaltw publish prepare game-linux
# Select the returned artifact ID:
basaltw publish upload ARTIFACT_ID --wait
# Inspect the upload using its returned job.id:
basaltw publish runs --id RUN_ID
```

The default record is `.basaltwater/publishing-complete.json`, configurable with
`project --record`. Its exact version-1 schema is:

```json
{"version": 1, "path": "exports/linux", "build_id": "internal-build-42", "digest": "SHA256_OF_FILE_INVENTORY"}
```

Use `complete` to calculate the digest; it is not the hash of a ZIP or directory
name. Use a version such as `v1.2.0` or a build identifier for `build_id`. It
appears in publish history and is sent to itch.io as the user version.
Build producers must finish the directory before writing the record. Changed
files invalidate it. Preparation does not run repository code or contact a
provider, and uploads use a retained private snapshot rather than live output.
`--wait` observes the worker for up to 600 seconds by default. Pass the result's
`job.id` to `runs --id` if the caller wait expires. The worker keeps ownership.

Each build completion record pins a directory, internal build identifier and
content digest. Snapshots reject links, special files, hard links and credential
paths. Native upload commands use fixed arguments and generated Steam VDFs
without `SetLive`; Steam default release/rollback always happen on Steamworks.
An interrupted dispatch is held for reconciliation rather than repeated.

The same content at the same provider/channel/app/depot returns the existing
run across retries and restarts. Cancellation after dispatch can leave remote
effects and is recorded as unknown. Inspect the provider, then use the panel's
reconciliation control. **Not submitted** permits retry only after a human
establishes that result. A zero exit status without an identified receipt is
uploaded-unverified, not proof that players can download the build.
Steam upload receipts must identify the requested AppID and a nonzero BuildID;
a success line for another app does not verify this upload.

<a id="unattended-uploads-and-promotion"></a>

## Preparation schedules and manual publishing

```bash
basaltw publish schedule game-linux --interval 60
basaltw publish jobs --json
basaltw publish job JOB_ID pause
basaltw publish job JOB_ID resume
basaltw publish job JOB_ID edit --interval 30
basaltw publish job JOB_ID remove
basaltw publish runs --json
basaltw publish cancel RUN_ID
```

The running panel polls every 15 seconds, independently of long agent prompts.
Schedule intervals are 5–43,200 minutes. Each overdue job prepares the latest
completed artifact once. Three consecutive preparation failures pause the job.
Resume accepts the current project configuration and schedules the next poll
one full interval later. Existing schedules now prepare only. Queued uploads
from earlier schedules are cancelled on upgrade. In-flight uploads retain
their history and can be cancelled from **Publish history**.

In **Prepared builds**, open a build and check its version, checksum and
destination. Check the approval box before uploading it. Upload history keeps
the build version, destination, approval, and provider BuildID after snapshot
cleanup. A changed destination configuration requires a fresh preparation.
Open **Publish history** to reconcile an uncertain upload or follow its provider
link directly from the run.

For an itch.io upload with a BuildID, select **Check this BuildID on itch.io**
in its history entry. The panel queries the original channel with the VM's
Butler session and records when the channel last reported the exact build as
current, pending or failed. Refresh the run to see the result. Butler 15.32.0
provides the structured status output this check uses. Confirm game and channel
download access separately on itch.io.

If Butler reports an assigned BuildID before an upload stops, **Publish history**
keeps that ID and offers the same read-only status check. Use the observation
when reconciling the upload. The run continues to require human reconciliation
before another upload can proceed to that destination.

If the latest check reports processing failed for that exact BuildID, select
**Record failed processing and allow retry**. The failed attempt and its BuildID
stay in history. Open the retained build and approve a new upload explicitly.

Steam beta promotion requires its own approval after upload. Manual imports and
approved uploads use separate workers and survive a panel restart. If a worker
itself stops, the panel recovers committed preparations and flags interrupted
dispatches for reconciliation. Preparation schedules require the panel service.

Each project can create one schedule at a time, including a paused schedule.
Repeated creation is rejected; use the existing job's controls instead. The panel
shows its identifier and links directly from the project to its schedule.
**Save interval** / `job edit --interval` accepts 5–43,200 minutes, keeps the
current enabled/paused state, destination authority and failures, and moves the
next poll to one full interval from saving. It cancels queued uploads for the
previous schedule revision. It does not resume a paused job or accept changed
project settings; use **Resume** deliberately for those actions.

**Remove schedule** / `job remove` stops polling and cancels only its queued
uploads. It keeps a removed job record, prior run history, provider receipts,
retained snapshots and successful/uncertain duplicate-detection records. Only
never-started queued dispatch reservations are released to permit safe retry.
Running or uncertain uploads remain tracked and need their cancellation/reconciliation
controls. Removed jobs cannot be edited or resumed; create a new schedule from
the project if needed. Pause, edits and removal invalidate a poll still preparing
a snapshot, so it cannot queue an upload after those controls return. Authentication
failure and local logout also cancel queued scheduled work without resurrecting
removed jobs. Existing duplicate schedules from an older version are preserved;
pause/remove extras explicitly.

For itch.io promotion, configure another channel of the same game and choose
**Prepare for another channel** under **Other build actions**. Approve the new
build in **Prepared builds**. The CLI command
`publish promote-itch ARTIFACT_ID DESTINATION_PROJECT` explicitly
re-uploads the exact retained bytes. Channel names
do not prove restricted visibility. Artifacts containing declared public writing
need destination-bound preparation/review instead of this shortcut.

For Steam, an uploaded numeric BuildID can create a **Steamworks release
handoff**, including rollback to a previously uploaded build. A human releases
that exact BuildID on the selected branch, then records it in the panel. Posts
linked to the release remain held until its completion is recorded.

Optional non-default beta promotion uses a separate publisher API key entered
through Accounts. It stays in a private VM file and is not needed for uploads.
**Observe and prepare beta promotion** checks app build history and current
branches, records the previous BuildID, and expires after five minutes.
**Promote to Steam beta** rechecks those observations, then validates current
project settings, writing reviews, timing and cancellation before dispatch. It reads
the branch back afterward. Repeated submission of the same prepared release
returns its saved operation rather than dispatching again.
`public`, `default`, implicit targets, unknown schemas and default aliases fail
closed. CLI equivalents are `beta-prepare RUN_ID BRANCH` and `beta-promote
RELEASE_ID`. API schemas need live qualification; use the Steamworks handoff
if unsupported. The API has no conditional branch-update guarantee, so avoid
concurrent external promotions during that operation. Audience stays unknown.

## Write, translate, review and publish posts

Writing and supplied translations start as drafts. Each final destination and
language revision requires a human review in the authenticated panel. Editing
the source invalidates dependent translations. Scheduled posts use explicit UTC
instants and a reviewed lateness window. Steam announcements and itch.io devlogs
initially export reviewed text for a human editor handoff; they do not advertise
automatic remote publication. A recorded human receipt is labelled
operator-confirmed, not provider-verified.

1. Open **Draft with an agent** and select **Prepare agent writing task** to
   draft source text or translate a selected revision. Review the prompt in the
   Agents form before starting the task. Agents return unreviewed plain text.
2. Import the final title/body for one project and language. A translation names
   its current source revision; old destination/language configurations and
   translation chains are rejected. Select a release gate when the post claims
   an update is live. Optional timing must include `Z` or an explicit UTC offset.
3. A human opens the revision, compares the source and final text, and chooses
   a review decision for the exact destination and language. Approval binds the
   revision hash, project/language configuration, timing and release dependency.
4. Export reviewed text or begin the editor handoff. At a scheduled time the
   panel makes the handoff ready only inside the reviewed window (default 60
   minutes; configurable 1–1,440). Late handoffs are held for a new review.
5. Paste the text into the Steam announcement or itch.io project devlog editor.
   Check final formatting and localization there before publishing. Record the
   published URL and confirm it matches the reviewed revision. A changed text
   needs a new local revision; exports and editor links never mark it published.

CLI draft input is UTF-8 JSON with `language`, `title`, `body` and optional
`source`, `replaces`, `release`, `publish_at` (Unix UTC seconds), `late_minutes`:

```bash
basaltw publish draft game-linux draft.json
basaltw publish export DRAFT_ID
# Ready the reviewed handoff, respecting its timing and release gate:
basaltw publish export DRAFT_ID --handoff
```

Imported approval fields are rejected. There is no CLI review/approval command.
Agents must not read credentials, alter the approval database, or use browser
tools to click human review/confirmation controls. Source replacement invalidates
dependent translations. English and Spanish are tested structurally in both
directions; other valid tags remain configurable without linguistic or provider
rendering claims. There is no automatic post submission, remote scheduling,
external edit detection, rich-asset support or Steam CSV conversion yet.

Files named `changelog*`, `release-notes*`, or `patch-notes*` in an artifact require
an approved body matching their bytes exactly. Preparation can reuse an existing
matching review for the same project/destination; schedules cannot approve new
text. Public itch.io uploads and automatic Steam beta promotions also respect
that review's timing window and release gate. Steam uploads may stage approved
notes before their public release; beta promotion rechecks approval immediately
before dispatch, and the final default release review stays manual on Steamworks.
Use **Attach reviewed release notes** to attach a review to a listed file.
To declare another public text file and attach its review, use
`publish artifact-text ARTIFACT_ID PATH DRAFT_ID`.
Projects still own human review of other player-facing game content; filename
detection cannot prove a binary or image contains no writing.

## State, limits and recovery

| Item | Location or limit |
| --- | --- |
| Operational records, approval authority and dispatch ledger | `~/.local/share/basaltwater/publishing/state.sqlite3`; private owner-only directory/files |
| Prepared builds | At most 100 records. Directory exports and GitHub imports retain files in `~/.local/share/basaltwater/publishing/artifacts/`. |
| GitHub import staging | Up to 2 GiB for the compressed download, plus the unpacked snapshot. Interrupted intake is shown in the panel and can be requested again. |
| Shared ZIP staging | `~/.local/share/basaltwater/publishing/archive-work/`. Allow space for the ZIP and unpacked files during preparation and upload, plus Steam working files during upload. Workers reclaim interrupted staging when they next take its lease. |
| Native itch.io credentials | `~/.config/itch/butler_creds` |
| Managed SteamCMD installation and native state | `~/.local/share/basaltwater/steamcmd/` |
| Optional Steam beta publisher key | `~/.local/share/basaltwater/publishing/steam-api.key` |
| Per-artifact limits | 10,000 regular files, 30 GiB, relative paths up to 1,024 UTF-8 bytes |
| Native upload limits | Six hours, 16 MiB total stream, 64 KiB parser tail; raw output is discarded |
| Writing | Title 200 characters, body 64 KiB UTF-8; panel agent prompts 4,000 bytes |
| Publishing form transport | 256 KiB to accommodate percent-encoded UTF-8 drafts; text limits remain unchanged |
| Panel/CLI status | Up to 200 selected records per kind, prioritizing enabled/paused jobs and actionable runs/drafts/releases; includes referenced projects and translation sources; panel displays 40 drafts |

Remove unused prepared builds through the panel or `publish remove-artifact ARTIFACT_ID`.
Active, ambiguous and release-linked artifacts cannot be removed. History,
reviews and the dispatch ledger remain durable; automatic history/receipt
pruning is not implemented. Provision space for retained copies and native
Steam build caches. No upload is dispatched when preparation runs out of space.
The manager never purges active builds to meet a quota.

Linked, foreign-owned or exposed state fails closed; repair only the identified
VM files as their owner after inspecting them. Do not delete the dispatch ledger
to clear a failed run. Reconcile unknown results through the panel first.
Maintenance, login and uploads share the same provider lock. Direct native CLI
invocations outside `publish` require operator coordination.

Database corruption, lock and write failures report unavailable state without
recreating the ledger or exposing database error text. Stop publishing work
before recovery and preserve the failing database and retained snapshots. Restore
a consistent private backup if available, then reconcile any operations whose
provider effects occurred after that backup before resuming schedules. Replacing
the database with empty state would lose the authority and duplicate-detection
records needed for safe recovery.

Accounts and records stay on the panel user's VM, outside the controller and
repository. Same-user processes and root can access native sessions and control
state: human review is a managed workflow boundary, not isolation from
unrestricted code running as that account. Separate accounts/VMs and provider
permissions define a stronger trust boundary. VM backups also contain credentials;
rebuilt VMs authenticate again rather than cloning them through this feature.

See the [publishing plan](../plans/game-publishing.md) and
[release communications plan](../plans/game-release-communications.md) for follow-on
provider qualification, rich assets, Steam locale CSV imports, website/blog,
social adapters, and reviewed campaigns.

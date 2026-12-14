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

Setup automatically uses the controller's signed-in GitHub CLI for Butler
and Godot release checks when available. The controller [shares release
metadata across setups](../operations/maintenance-timers.md#github-release-checks)
for 20 minutes. This lookup requires no publishing account or GitHub token
on the VM. The VM can still check anonymously. The weekly update timer
adds up to two hours of randomized delay after 06:30 on Sunday.

If GitHub rate limits the Butler release check or a temporary outage persists,
repeat setup warns and keeps the installed version. The active directory must
match the saved tag and archive digest, and the executable and both libraries
must be present with safe ownership and permissions. First installs still
require GitHub release data. Rerun setup after the reported reset time or let
the weekly timer check for updates. A failed scheduled check remains visible
in `journalctl -u auto-update-godot.service`.

Enable the [HTTPS web panel](../services/web-panel.md#install-and-sign-in), then select
**Publishing → Accounts**.

- **itch.io API key.** Generate a key for this VM on itch.io and paste it into
  the panel. Butler verifies it before Basaltwater replaces any saved identity.
  Keys generated in itch.io account settings carry that account’s API
  permissions. Use a dedicated publishing account when possible.
- **Authorize Butler in the browser.** Open the authorization link in a new
  tab. After approval that tab may show a connection error at `127.0.0.1`.
  Copy its full address and paste it into **Butler callback URL** in the panel
  tab. The resulting key is scoped to Butler’s publishing API. To repeat
  browser authorization, first remove the saved session.
- **Steam.** Enter the build account name, then answer the password and Steam
  Guard prompts. Responses go to SteamCMD’s input.

Interactive sign-in updates automatically while the panel is visible and
checks for the latest prompt when you return to the tab. With JavaScript
disabled, use **Refresh sign-in status**. Sessions expire after 15 minutes.
Use a VM terminal for prompts the panel cannot handle. HTTP and root-profile
panels provide read-only status.

SSH fallback, as the same non-root VM account:

```bash
basaltw publish auth login butler
basaltw publish auth login steamcmd --username BUILD_ACCOUNT
basaltw publish status --json
```

Authentication commands require an interactive terminal. There are no password
or token command-line arguments. A successful native exit and saved credentials
are required. The panel shows **Local session saved** when it finds credentials
on the VM. SteamCMD creates its configuration during initialization, so
Basaltwater checks for a cached login before showing this status. Actual
uploads revalidate the session and never wait for interactive input.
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

**Add from itch.io** lists editable games when the VM has an itch.io account API
key. With a Butler browser session, enter the game’s itch.io URL or
`owner/game`. The importer can show Butler channels with the current and pending
versions and build IDs. It also accepts a new channel name and a planned
GitHub archive filename before the first release exists.

For manual entry, open **Projects → Add a destination → Set up a destination manually** and choose **Add itch.io destination** or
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

Use a single destination with the app’s DepotIDs when all platforms should ship
as one Steam app build. Each destination produces its own app build. Basaltwater
generates the SteamPipe scripts from the reviewed artifact and uses the internal
upload ID as the Steam build description.

### Import a GitHub release

Save the GitHub `owner/repo` and the destination's exact archive filename or
filename template. `{tag}` uses the whole tag (such as `v1.2.3`), and
`{version}` removes one leading lowercase `v` (such as `1.2.3`). For example,
`Game_{version}_linux-x64.tar.gz` selects `Game_1.2.3_linux-x64.tar.gz` from
`v1.2.3`. An itch.io channel or a single-depot Steam destination uses one
archive per build.

For a saved Steam or itch.io destination, use **Choose GitHub release** to
choose an archive from recent published tags. Basaltwater checks the selected
asset ID, size, and SHA-256 before download. If the asset is replaced, reopen
the picker to review the new selection. For older releases, use **Find a
release by tag**.

For a Steam app that ships multiple platforms, add the other DepotIDs in
**Additional Steam depot IDs**. Configure GitHub Releases as the build source.
Use **Choose GitHub release** to select a different archive for each of up to
eight depots from one published tag. The panel reviews one app build with
all archive names and checksums. SteamCMD uploads the grouped build in one
operation, followed by the usual separately approved beta promotion.
The picker covers up to 15 recent releases and 20 eligible archives per release.
For recurring releases, fill **Steam depot archive filenames** with one
`DEPOT_ID=filename` entry per line. For example, use `1234=game-windows-{tag}.zip`
and `1235=game-linux-{version}.tar.gz`. With every depot mapped, you can prepare
the latest release, enter a specific tag, or enable a preparation schedule.
The release picker starts with the matching files selected when available.
Preparation waits until every mapped archive is uploaded on the same release.
Update the filename mappings when changing the depot list, or clear the
field to go back to selecting archives in the picker.
Find the DepotIDs in Steamworks and check that the right depots are included in
the package used for beta testing.
HDD and SMB retention work for each selected archive. Keep room on the SSD
to unpack all selected depots together during preparation and upload.

Basaltwater resolves the release tag to its commit. With a configured
**GitHub Actions workflow**, it links a uniquely matching successful run
for that tag and commit as a lookup. A signed artifact attestation can
identify the run and attempt that produced the exact archive.
Enable **Require signed GitHub artifact attestations** to require verification
for every selected archive before preparation. This setting requires release
archives from the configured GitHub repository. Install a current `gh`,
save GitHub credentials with read access to the repository and its
attestations, and have Actions attest the final archive that it attaches
to the release. When a workflow is configured, Basaltwater also requires it
as the signer. Private repository attestations require a GitHub plan that
supports them. See [GitHub CLI attestation verification](https://cli.github.com/manual/gh_attestation_verify).

The publisher automatically uses the account saved in GitHub CLI. Sign in from
the HTTPS panel's **Git & credentials** page, or save a repository-scoped token
with read access to Contents there. Install GitHub CLI with `--gh`. Public
releases also work without a login. To seed a token during provisioning, first
save it on the controller:

```bash
basaltw credentials set publisher-github --service github --destination 192.168.20.45
basaltw credentials set builder-github --service github --destination 192.168.20.46
```

Add `--gh --git-access read --git-auth-credential publisher-github` to the
publisher's setup command and use `builder-github` with those flags on the
builder. Use separate tokens with access to the repositories each VM needs.
See [GitHub access during setup](../agents/git-access.md#github).

Use **Check GitHub access** to verify the VM’s account with GitHub. Then open
**Choose GitHub release** for the destination to check that the account can
read that repository. If your organization enforces SAML SSO or restricts
OAuth apps, authorize GitHub CLI for the organization or ask the organization
owner to approve it. If you use expiring GitHub CLI credentials, sign in on the
publisher directly so its CLI can refresh them. Copying the access token alone
gives the VM a credential that expires without a refresh token. See
[GitHub CLI authentication](https://docs.github.com/en/github-cli/github-cli/authenticating-with-github-cli)
and [GitHub API authentication](https://docs.github.com/en/rest/authentication/authenticating-to-the-rest-api).

The publisher needs DNS and outbound HTTPS access to `github.com`,
`api.github.com`, `release-assets.githubusercontent.com`, and
`objects.githubusercontent.com`. Check the VM’s clock and system CA store if
the panel reports an HTTPS error.

GitHub Actions should finish building and testing, attach the final archives to
the release, and publish it once the uploads are complete. The publisher reads
published GitHub Release assets. Standard Actions run artifacts are useful for
passing files between CI jobs. Keep itch.io and Steam sessions on the publisher.

Select **Import latest GitHub release** to use GitHub's designated latest stable
release. **Track prereleases** follows the most recently published prerelease
among the first 30 releases returned by GitHub. Drafts are excluded from both
tracks. If the selected release lacks the configured archive, preparation reports
that issue. Use **Find a release by tag** to select archives from either track.
If the picker shows only some archives, choose **Show all archives** for that tag.

In **Choose GitHub release**, **Reuse this selection for future releases**
saves the selected filename or depot mapping while queuing that release's exact
archive identities. Choose version patterns when the filenames contain the release
version, and verify the suggested patterns in the archive list. If the saved
settings change, review builds again under the new destination revision and
resume any preparation schedule.

The worker checks GitHub's asset size and SHA-256 before extracting the archive.
The resolved tag becomes the build version and the asset identity is retained
in history. Import supports single-volume ZIPs with stored or deflated files and
gzip-compressed GNU/ustar archives with regular files and directories. The limit
is 2 GiB compressed, with the normal [unpacked artifact limits](#state-limits-and-recovery).
Preserve executable bits when packaging Linux builds. Put the game files at the
distribution root or enable **Remove the outer archive folder** if the entire
game is inside one directory. Review and approve the result under **Prepared builds**.

#### Retain GitHub archives on an HDD or Samba share

Use `--publishing-storage DISK` with the same disk name as `--storage-mount`.
Setup creates a private `.basaltwater-github-archives` directory on the disk.
New destinations in the panel start with this path in **Archive storage
mount**. Use `--no-publishing-storage` in `basaltw patch` to restore the local
default for new destinations. For Samba, enter the path of a dedicated writable
share mount. Clear the field on an individual destination to keep its expanded
snapshots on local storage. The [standalone setup](game-publishing.md#one-publishing-vm-with-github-actions)
shows both options.

A mount change applies to new preparations. Previously prepared records keep
their original storage location, and destination settings changes require a
new preparation before upload.

During upload the worker copies the compressed archive to its private SSD
workspace, verifies its size and SHA-256, then checks the unpacked file manifest
against the reviewed build. It can upload those bytes even if the GitHub asset
has been replaced or removed. For a missing or changed archive, choose
**Restore reviewed archive from GitHub** on the prepared build. Basaltwater
fetches the original asset ID and checks its size and SHA-256 before replacing
the retained archive. If GitHub no longer has those bytes, restore them from
backup or import the replacement as a new build. Approve a new upload after
restoring. When the archive disk is unmounted, scheduled GitHub imports keep
checking at the configured interval. Bring the mount back before retrying a
manual import or restore. If the archive directory on a managed disk is missing,
reapply setup to recreate it. The worker cleans up removed or interrupted
archives in the background and retries when the mount is available. Channel
promotions can share a retained archive until the last prepared build using it
is removed.

### Connect to an optional Gogs mirror

You can link a credential-free **Gogs repository URL** from a publishing
destination. The itch.io importer’s **Check Gogs access** action uses the
publisher’s setup-managed Git HTTPS trust or credentials to read the default
branch. Saving the link works without Gogs access on the publisher. For a
Gogs-backed builder, point **Shared ZIP directory** at the builder handoff.
GitHub release imports continue to read the GitHub repository directly.

For the [three-VM setup](game-publishing.md#three-vms-with-shared-build-storage),
save an initial admin password and add Gogs to the storage VM. You can include
these flags in the initial setup or use `patch` on a running VM.

```bash
basaltw credentials set gitadmin --service gogs --destination 192.168.20.44
basaltw patch 192.168.20.44 gitadmin \
  --gogs :3000 /srv/release-data/gogs --ssl \
  --gogs-source 192.168.20.12/32 --gogs-source 192.168.20.46/32
```

Open `https://192.168.20.44:3000/` from the allowed admin workstation. Trust
the verified certificate as described in [Gogs installation](../services/gogs-install.md).
In Gogs, start a migration with the GitHub HTTPS clone URL, select the local
repository owner, and enable the mirror option. If the source is private,
make the mirror private and give Gogs its own GitHub token scoped to read that
repository. Gogs retains upstream credentials for future syncs. Create a Gogs
account with read access for each VM that needs the mirror.

On the controller, save the builder's Gogs password and configure HTTPS
access. Verify and enroll the storage VM's SSH host key first if needed.

```bash
basaltw credentials set builder-git --service git --destination https://192.168.20.44:3000
basaltw patch 192.168.20.46 builder --git-access read \
  --git-credential https://192.168.20.44:3000 builder-git \
  --git-ca-certificate https://192.168.20.44:3000 \
    ssh://gitadmin@192.168.20.44/etc/nginx/ssl/192.168.20.44.crt
```

Those client flags also work during initial setup. In the builder's checkout,
add Gogs as a named remote and fetch its branches when you need the local copy.
Replace the owner and repository with the ones you configured in Gogs.

```bash
git remote add --no-tags gogs https://192.168.20.44:3000/team/example-game.git
git fetch gogs
```

Use GitHub for release tags and ZIPs. A Git mirror can lag GitHub and does not
copy GitHub release assets or establish a Git LFS mirror. For projects that
already store LFS assets on Gogs, use the same origin-scoped trust and login
on any VM that checks them out. The publisher needs Gogs access only if it has
a local checkout that reads Git or LFS from Gogs. In that case, include the
publisher in the storage VM's `--gogs-source` list and apply the client flags
with its own Gogs account. See [self-hosted Git and LFS](../agents/git-access.md#self-hosted-https-and-git-lfs).

### Import a shared build ZIP

For the managed two-VM and three-VM setups, use the
[automatic build handoff](#automatic-handoff-from-a-build-vm). Use the steps
below for an existing ZIP that a producer places directly in a shared directory.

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

<a id="package-a-build-for-handoff"></a>
<a id="hand-off-a-build-between-the-two-shares"></a>

#### Automatic handoff from a build VM

Wrap the game's export recipe with `publish build` in the
[two-VM](game-publishing.md#two-vms-with-an-ssd-and-hdd-each) or
[three-VM](game-publishing.md#three-vms-with-shared-build-storage) setup.
Use a distinct stream name for each game and platform. Pass the build's
unique version from your recipe.

```bash
basaltw publish build exports/web /mnt/build-exports example-game-web v1.2.3 -- ./scripts/export-web
```

The command packages a successful export and commits a complete submission to
the SMB inbox. The returned submission ID means the request reached the share.
The storage service runs about every 30 seconds, copies build reports to the
readable stream directory, and verifies each ZIP before updating the
completion record. Configure that stream's directory in the panel. **Build
jobs** shows the latest reported recipe and latest received ZIP for each
configured source. A build with no heartbeat for two minutes appears as stale.
If a submitted build has no receipt after five minutes, check the inbox
service log on the storage host.
Use **Schedule build preparation** to have new builds
show up for review automatically. Each poll prepares the latest received
version. Storefront uploads still require approval.

If submission fails before reaching the share, restore the SMB mount and use
`basaltw publish submit exports/web /mnt/build-exports example-game-web v1.2.3`
to send an already completed export. Packaging uses temporary space alongside
the export.
Accepted submissions are removed from the inbox. A repeated version can
reuse the same bytes, and a version collision requires a fresh version name.
Keep retained ZIPs for approval and retries.

For a submission that does not appear, check `journalctl -u
basaltwater-publishing-inbox.service` on the storage host using the submission
ID. Rejected requests stay in `.basaltwater-publishing` beside the configured
inbox for inspection and cleanup by the storage administrator. The receiver
retries storage I/O failures. Incomplete uploads remain hidden if the builder was
interrupted and can be removed once the original submission process has stopped.

Older installations can still move preexisting `archive-complete` records with
[`publish archive-transfer`](../reference/cli-project-workflows.md#vm-game-publishing).
To enable automatic handoff on an existing two-VM setup, run these on the
controller using the same VM accounts as the original setup.

```bash
basaltw patch 192.168.20.47 publisher \
  --publishing-inbox /srv/release-data/incoming /srv/release-data/builds publisher
basaltw patch 192.168.20.48 builder --publishing-client
```

For three VMs, patch the Samba VM as the storage host and use the
`smb_builds_read` group in place of `publisher` for read access.
The publisher can keep using its current destination settings for older builds.
Set **Shared ZIP directory** to the stream directory on the publisher. Update
the storage host's inbox runtime to pick up `publish build` submissions.
Receivers that use the older inbox format leave new recipe submissions queued
until upgraded. They can still receive completed exports sent with
`publish submit`. If an earlier mixed-version attempt was already rejected,
update the receiver and resend the completed export with `publish submit`.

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

For itch.io, retries reuse the existing upload when the files, channel and
version match. A new version needs fresh approval even if the files are
unchanged. Steam can reuse identical files for the same app and depots across
versions. These checks survive restarts. The panel opens the exact run after
upload or beta approval. Use the run’s link to return to its prepared build.

Cancellation after dispatch can leave remote effects. An interrupted upload stays active
until the storefront tool exits, then it needs reconciliation. Inspect the
storefront before recording an outcome. **Not submitted** permits retry only
after a human establishes that result. If the tool could not start, the run
reports a preflight failure and you can approve again after fixing the setup.
A zero exit status without an identified receipt is uploaded-unverified.
Steam upload receipts must identify the requested AppID and a nonzero BuildID;
a success line for another app does not verify this upload.

<a id="unattended-uploads-and-promotion"></a>

## Preparation schedules and manual publishing

```bash
basaltw publish schedule game-linux --interval 60
basaltw publish schedule game-web --source github --interval 30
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
completed artifact once. A GitHub schedule checks its selected track and skips
the asset it already prepared. A new asset ID or checksum can prepare another
build even if the tag is unchanged. Use a specific tag for a release that the
schedule skipped between polls. Select a source when a project combines GitHub
with completed builds. Polling every 30–60 minutes is a reasonable starting
point when several public destinations share an anonymous GitHub API quota.
An empty shared ZIP stream or GitHub release track keeps waiting for its first
build. If a GitHub release is published before CI attaches the selected archive,
the schedule keeps checking. Verify the saved archive name if it keeps waiting
after CI finishes. GitHub rate limits and temporary network or service failures
delay the next check automatically. The schedule shows the reason and the next
check time. GitHub checks continue while the storefront is signed out. Three
consecutive configuration or preparation failures pause the job.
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

**Activity → GitHub release activity** groups the latest ten tags recorded by
the panel. Open a tag to see the most recent record per destination, including Steam beta
promotions and itch.io processing checks. The displayed times come from the
panel's saved records. Follow a receipt to request another provider check.

Basaltwater automatically checks processing after Butler reports a successful
upload with a BuildID. Checks stop when itch.io reports completion or failure,
or after several attempts with increasing delays. Select **Check this BuildID
on itch.io** in its history entry to check again. The panel queries the original
channel with the VM's Butler session and records when it last reported the exact
build as current, pending or failed. Butler 15.32.0
provides the structured status output this check uses. Confirm game and channel
download access separately on itch.io.

Use **View itch.io channels** on a saved destination to see the current and
pending versions Butler reports for the whole game. In **Prepared builds**,
**Compare with current itch.io build** runs Butler's `push-preview` on the
verified build. It shows a point-in-time comparison with the reported channel
BuildID, or identifies the first build on a channel. Run it again after an
external upload if you need a fresh comparison. It makes no storefront changes
and requires Butler 15.32.0 or newer.

**Run SteamPipe preview** in **Prepared builds** uses the VM's SteamCMD
session and generates manifests for the exact reviewed files. This is
SteamPipe's local preview mode and it creates no Steam BuildID. The panel
keeps the result and clears the temporary manifests after the check.
Keep enough local disk space to unpack any retained depot archives.
Use the separate upload approval when ready to submit the build.
Steam uploads also clear their temporary SteamPipe output, including the chunk
cache. This saves disk space at the cost of rebuilding the local cache on the
next upload.
See the [SteamPipe build script reference](https://partner.steamgames.com/doc/sdk/uploading).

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
Repeated creation is rejected; use the existing job's controls instead. Follow
the project link to its schedule for the last check and latest prepared build.
Open the build version to review it from there. The panel checks for scheduled
work every 30 seconds while the tab is visible and no preparation is active.
**Save interval** / `job edit --interval` accepts 5–43,200 minutes, keeps the
current enabled/paused state, destination authority and failures, and moves the
next poll to one full interval from saving. It cancels queued uploads for the
previous schedule revision. It does not resume a paused job or accept changed
project settings; use **Resume** deliberately for those actions.

**Remove schedule** / `job remove` stops polling and cancels only its queued
uploads from older versions when present. It keeps a removed job record, prior run history, provider receipts,
retained snapshots and successful/uncertain duplicate-detection records. Only
never-started queued dispatch reservations are released to permit safe retry.
Running or uncertain uploads remain tracked and need their cancellation/reconciliation
controls. Removed jobs cannot be edited or resumed; create a new schedule from
the project if needed. Pause, edits and removal invalidate a poll still preparing
a snapshot. Authentication failure and local logout also cancel legacy queued
scheduled uploads. If you have duplicate schedules from an older version, use
the panel to pause or remove the extras.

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

Branch lookup and beta promotion use a Steamworks publisher API key from a group
that contains the AppID and has General API permissions. Save it under
**Accounts → Steamworks API**. The key stays in a private VM file. SteamCMD uses
its own sign-in for uploads. See the [Steamworks publisher key setup](https://partner.steamgames.com/doc/webapi_overview/auth).

The upload receipt shows beta branch names and their last observed BuildIDs if
the panel checked the app's branches recently. Use **Load Steam beta branches**
for the first lookup or **Refresh Steam beta branches** to check again. The picker
labels branches Steam reports as password-protected. Check access in Steamworks
before approving a test release.
**Review beta promotion** rechecks app build history and the selected branch,
records the previous BuildID, and creates a review that expires after five minutes.
**Promote to Steam beta** rechecks those observations, then validates current
project settings, writing reviews, timing and cancellation before dispatch. If
the approved BuildID is already live, the panel records that result. Otherwise,
it sends the promotion once and reads back the branch even if the write response
is lost. Repeated submissions of the same review return the saved operation.

An unresolved promotion blocks later promotions to that app and branch. In
**Steam releases**, select **Check live BuildID on Steam** to verify the exact
approved BuildID or see what the branch reports. For manual reconciliation,
verify the outcome in **Steamworks Builds & Betas**, then select **Record the
outcome manually** to record it on the promotion run. If you confirmed the
promotion was never applied, the release card offers **Check branch again**
to prepare a fresh review.

`public`, `default`, implicit targets, unknown schemas and default aliases fail
closed. CLI equivalents are `beta-prepare RUN_ID BRANCH` and `beta-promote
RELEASE_ID`. API schemas need live qualification; use the Steamworks handoff
if unsupported. The API has no conditional branch-update guarantee, so avoid
concurrent external promotions during that operation.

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
In **Prepared builds**, **Prepare bundled text for review** opens the verified
text in **Writing & translations** and attaches it to the build. You can then
record a human review there. This shortcut supports UTF-8 files totaling up to
64 KiB per build. If an older shared ZIP preparation lacks the shortcut,
prepare the same ZIP again while it is available. The upload still requires
its own approval.
To declare another public text file and attach its review, use
`publish artifact-text ARTIFACT_ID PATH DRAFT_ID`.
Projects still own human review of other player-facing game content; filename
detection cannot prove a binary or image contains no writing.

## State, limits and recovery

| Item | Location or limit |
| --- | --- |
| Operational records, approval authority and dispatch ledger | `~/.local/share/basaltwater/publishing/state.sqlite3`; private owner-only directory/files |
| Build jobs | The panel shows the latest recipe per configured local export or shared stream, and up to five recent GitHub runs per repository or selected workflow. GitHub checks run while the Publishing tab is open, with at least three minutes between checks of the same source. |
| Prepared builds | At most 100 records. Directory exports and default GitHub imports retain files in `~/.local/share/basaltwater/publishing/artifacts/`. A configured GitHub mount retains compressed archives. |
| GitHub import staging | Up to 2 GiB for the compressed download, plus the unpacked build. Interrupted intake is shown in the panel and can be requested again. |
| Mounted archive and shared ZIP staging | `~/.local/share/basaltwater/publishing/archive-work/`. Allow SSD space for the compressed and unpacked files during preparation and upload, plus Steam working files during upload. Preparation and upload can overlap. Workers reclaim interrupted staging when they next take its lease. |
| Native itch.io credentials | `~/.config/itch/butler_creds` |
| Managed SteamCMD installation | `~/.local/share/basaltwater/steamcmd/` |
| Native SteamCMD credentials | Usually `~/Steam/config/config.vdf`. Older clients may store it under `~/.local/share/Steam/config/` or the launcher's `config/` directory. |
| Optional Steam beta publisher key | `~/.local/share/basaltwater/publishing/steam-api.key` |
| Per-artifact limits | 10,000 regular files, 30 GiB, relative paths up to 1,024 UTF-8 bytes |
| Native upload limits | Six hours, 16 MiB total stream, 64 KiB parser tail; raw output is discarded |
| Writing | Title 200 characters, body 64 KiB UTF-8; panel agent prompts 4,000 bytes |
| Publishing form transport | 256 KiB to accommodate percent-encoded UTF-8 drafts; text limits remain unchanged |
| Panel/CLI status | Up to 200 recent records per kind, prioritizing enabled/paused jobs and actionable runs/drafts/releases. Referenced projects, translation sources, and attached reviews are also retained in the view. The panel displays 40 recent drafts plus any older reviews linked to retained builds. |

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

# Publishing games from a VM

Use **Publishing** in the Basaltwater HTTPS panel to sign in to itch.io and
Steam, prepare builds, approve uploads, and track provider BuildIDs. If GitHub
Actions already packages your game, a single publishing VM can fetch the release
archives. You can also develop and publish on one VM, use a separate builder,
or give shared storage its own host.

## Install and authenticate

Run the setup examples from your Basaltwater controller. Substitute your
Proxmox node, guest addresses, trusted client addresses, and storage pools.
The examples use x86-64 Debian 13, `local-lvm` on SSD, and `bulk-lvm` on HDD.
Register the node with `basaltw proxmox add NAME ADDRESS` if needed and
[enroll its verified SSH host key](../operations/ssh-connections-and-keys.md#first-connection-during-setup)
in the same workspace. Run `basaltw proxmox probe NAME` to check SSH access,
the guest bridge and gateway, and which disk pools support `images`. Check
free space with `pvesm status` on the node. Verify storage for cloud-init
(`snippets`) and Debian image staging (a file-based `import` or `iso` pool)
in Proxmox. Reserve an unused guest IP and include the controller and browser
addresses in `--access-source`.

Use `--key PATH` to select the guest SSH identity. The matching `.pub` file
is required for initial provisioning. Register a separate node identity with
`basaltw proxmox add NAME ADDRESS --key PATH` or select it for one setup with
`--provision-key PATH`. Add `--dry-run` to preview a setup locally. The bare
`--web-panel-password` flag prompts privately during setup and sets the HTTPS
panel password.

### One publishing VM with GitHub Actions

Use this setup when your workflow tests the game and attaches the packaged
builds to a GitHub Release. The VM needs outbound access to GitHub, Debian
package mirrors, itch.io, and Steam. On networks with restricted egress, check
the [Steam network requirements](https://help.steampowered.com/en/faqs/view/2EA8-4D75-DA21-31EB).
GitHub Actions packages the build and the VM handles preparation, storefront
sign-in, and human approval. Local build tools, a builder VM, and Gogs are
optional.

```bash
basaltw setup server_lite 192.168.20.43/24 publisher \
  --provision-on pve1 --base debian-13 \
  --name game-publisher --hostname game-publisher \
  --cores 2 --memory 1.5G \
  --storage root local-lvm 32G --disk-ssd root \
  --swap-file burst /swapfile 2G \
  --access-source 192.168.20.10/32 192.168.20.12/32 \
  --gh \
  --publishing-tool butler --publishing-tool steamcmd \
  --web-panel --ssl --web-panel-password
```

Use the SSD alone for small builds. With `--gh`, sign in and browse repositories
from the panel as described in [Import a GitHub release](#import-a-github-release).
Keep the publishing ledger, provider logins, swap, and temporary upload files
on the SSD. For more archive capacity, choose one of these options.

- **Attached HDD.** Add these flags to the same setup command.

  ```bash
  --storage release-data bulk-lvm 256G \
  --storage-mount release-data /srv/release-data ext4 empty \
  --publishing-storage release-data
  ```

  Setup creates a private archive directory on the HDD and fills in
  **Archive storage mount** for new publishing destinations. Keep that value
  when adding a GitHub destination.
- **Samba share.** Use a dedicated share and account with write access. Save
  the password with `basaltw credentials set publisher-archives --service smb --destination //192.168.20.44/release_archives`.
  Add `--mount-smb /mnt/release-archives 192.168.20.44 publisher-archives release_archives /`
  to setup and set **Archive storage mount** to `/mnt/release-archives`.

Basaltwater downloads and retains compressed archives on the selected mount
and uses SSD workspace to verify and unpack them. The 32 GiB SSD is a starting
point for small games. Allow space for the compressed and extracted build during
both preparation and upload, plus SteamCMD's working files. Preparation and
upload can overlap. GitHub release imports accept compressed assets up to 2 GiB.

### One VM for development and publishing

Use this setup for a trusted Godot project that you develop and export on the
same VM that publishes it. The SSD holds the checkout, exports, panel history,
and provider sessions. You can use the repository's own build toolchain for
other engines. The Codex session and publishing sessions belong to the same
VM account. Choose a multi-VM setup when storefront credentials need their
own host.

```bash
basaltw setup agent_vm 192.168.20.41/24 agent \
  --provision-on pve1 --base debian-13 \
  --name game-dev --hostname game-dev \
  --cores 4 --memory 8G \
  --storage root local-lvm 80G --disk-ssd root \
  --swap-file burst /swapfile 4G \
  --access-source 192.168.20.10/32 192.168.20.12/32 \
  --codex --godot \
  --publishing-tool butler --publishing-tool steamcmd \
  --web-panel --ssl --web-panel-password
```

Clone your game and run its normal export on the VM. Install any export
templates or SDKs that the project requires. Use a [completed local export](#import-a-completed-local-or-builder-export)
for the panel's build source. Follow the [agent authentication guide](../agents/agent-authentication.md)
to finish signing in to Codex on the VM.

### Two VMs with an SSD and HDD each

| VM | Example address | SSD | HDD |
| --- | --- | --- | --- |
| Publisher | `192.168.20.47` | 32 GiB for Debian, the panel, storefront sessions, swap, and temporary uploads | 256 GiB for incoming and retained ZIPs |
| Builder | `192.168.20.48` | 32 GiB for Debian, Godot, and build tools | 256 GiB for the checkout, build output, and local exports |

The publisher hosts a writable Samba inbox for the builder and keeps its
retained ZIPs in a separate local directory on the same HDD. The panel account
has read access to the retained ZIPs. Clone from your existing Git host.
The commands use two registered Proxmox nodes, each with its own SSD and HDD
pools. To run both VMs on one node, use its name in both commands and allow
5.5 GiB of guest RAM at the example sizes. Proxmox startup order applies within
each node. Bring the publisher up before the builder needs its SMB mount.

#### 1. Publishing VM

Save the same Samba password for both the server account and the builder's
mount. Each command prompts for it.

```bash
basaltw credentials set build-writer --service samba --destination 192.168.20.47
basaltw credentials set build-writer --service smb --destination //192.168.20.47/incoming_write

basaltw setup server_lite 192.168.20.47/24 publisher \
  --provision-on pve-publish --base debian-13 \
  --name game-publisher --hostname game-publisher \
  --start-order 10 --start-delay 30 \
  --cores 2 --memory 1.5G \
  --storage root local-lvm 32G --disk-ssd root \
  --storage release-data bulk-lvm 256G \
  --storage-mount release-data /srv/release-data ext4 empty \
  --swap-file burst /swapfile 2G \
  --access-source 192.168.20.10/32 192.168.20.12/32 \
  --samba --samba-source 192.168.20.48/32 \
  --share write incoming /srv/release-data/incoming build-writer \
  --publishing-inbox /srv/release-data/incoming /srv/release-data/builds publisher \
  --publishing-tool butler --publishing-tool steamcmd \
  --web-panel --ssl --web-panel-password
```

#### 2. Build VM

Run this after publishing VM setup completes. The builder mounts the publisher's
inbox and builds from its own HDD. Size the builder's RAM and disks for your
project, and install any export templates it requires.

```bash
basaltw setup server_dev 192.168.20.48/24 builder \
  --provision-on pve-build --base debian-13 \
  --name game-builder --hostname game-builder \
  --start-order 20 \
  --cores 4 --memory 4G \
  --storage root local-lvm 32G --disk-ssd root \
  --storage build-data bulk-lvm 256G \
  --storage-mount build-data /srv/build-data ext4 empty \
  --ssh-access-source 192.168.20.10/32 --ssh-access-source 192.168.20.12/32 \
  --mount-smb /mnt/build-exports 192.168.20.47 build-writer incoming_write / \
  --publishing-client --godot --git-lfs

basaltw ssh 192.168.20.48 --username root -- \
  sh -ec 'cd /srv/build-data
    mountpoint -q . || { echo "Mount /srv/build-data first" >&2; exit 1; }
    install -d -m 0750 -o builder -g builder work'
```

As `builder`, clone your game into `/srv/build-data/work` and run its export.

#### Connect the build recipe to Publishing

Wrap the builder's export command from the project checkout. Substitute the
export directory, stream name, build version, and recipe command. Basaltwater
reports progress, then packages and delivers a successful export over SMB.
The inbox service verifies and files it automatically.

```bash
basaltw publish build exports/web /mnt/build-exports example-game-web v1.2.3 -- ./scripts/export-web
```

In the panel, set **Shared ZIP directory** to
`/srv/release-data/builds/example-game-web`. Follow the build under
**Activity → Build jobs**. Choose **Schedule build preparation**
once for automatic intake, or choose **Prepare latest shared ZIP** after the
inbox service has filed the build. Review and approve the upload in the panel.
Keep the versioned ZIP for approval and retries. Allow space on the publisher
HDD for both copies during handoff. Size the SSD for
temporary copies of the ZIP and its extracted files during both preparation
and upload, plus SteamCMD's working files. Preparation and upload can overlap.
See [automatic handoff and recovery](game-publishing-operations.md#automatic-handoff-from-a-build-vm)
if a submission does not appear.

### Three VMs with shared build storage

| VM | Example address | Storage and role |
| --- | --- | --- |
| Storage | `192.168.20.44` | 32 GiB SSD for Debian and 256 GiB HDD for build ZIPs and optional Gogs data |
| Publisher | `192.168.20.45` | 32 GiB SSD for the panel, credentials, ledger, imported GitHub builds, and temporary uploads. Reads builder ZIPs from Samba. |
| Builder | `192.168.20.46` | 64 GiB SSD for the checkout, SDKs, and exports. Clones from GitHub and writes finished ZIPs to a Samba inbox. |

The builder and publisher have distinct Samba accounts. Use two directories on
the HDD so Basaltwater can manage each share's permissions independently. A
storage-side handoff copies a completed version from the writable inbox to the
publisher's read-only share. The examples start the storage VM first when
Proxmox boots. Adjust its startup delay for the time your storage VM needs.

On a constrained Proxmox node, check memory for all running guests before
provisioning. The commands below reserve 7.5 GiB between them. Size the build VM
for the actual export and allow for [Proxmox memory admission](../reference/cli-proxmox-setup.md#proxmox-provisioning-flags).

#### 1. Storage VM

Save both Samba passwords in the controller's credential store. Enter each
password interactively.

```bash
basaltw credentials set build-writer --service samba --destination 192.168.20.44
basaltw credentials set release-reader --service samba --destination 192.168.20.44

basaltw setup server_lite 192.168.20.44/24 gitadmin \
  --provision-on pve1 --base debian-13 \
  --name game-storage --hostname game-storage \
  --start-order 10 --start-delay 30 \
  --cores 2 --memory 2G \
  --storage root local-lvm 32G --disk-ssd root \
  --storage release-data bulk-lvm 256G \
  --storage-mount release-data /srv/release-data ext4 empty \
  --ssh-access-source 192.168.20.10/32 --ssh-access-source 192.168.20.12/32 \
  --samba --samba-source 192.168.20.45/32 --samba-source 192.168.20.46/32 \
  --share write incoming /srv/release-data/incoming build-writer \
  --share read builds /srv/release-data/builds release-reader \
  --publishing-inbox /srv/release-data/incoming /srv/release-data/builds smb_builds_read
```

#### 2. Publishing VM

Save the same `release-reader` password under the client share destination.
This VM uses 1.5 GiB RAM and 2 GiB local swap as a starting point. Increase the
SSD size for retained GitHub imports, plus the largest ZIP, its unpacked files,
and SteamCMD's working files during overlapping preparation and uploads.

```bash
basaltw credentials set release-reader --service smb --destination //192.168.20.44/builds_read

basaltw setup server_lite 192.168.20.45/24 publisher \
  --provision-on pve1 --base debian-13 \
  --name game-publisher --hostname game-publisher \
  --start-order 20 \
  --cores 2 --memory 1.5G \
  --storage root local-lvm 32G --disk-ssd root \
  --swap-file burst /swapfile 2G \
  --access-source 192.168.20.10/32 192.168.20.12/32 \
  --mount-smb /mnt/publishing-inbox 192.168.20.44 release-reader builds_read / \
  --publishing-tool butler --publishing-tool steamcmd \
  --web-panel --ssl --web-panel-password
```

For GitHub releases, add `--gh`. In **Git & credentials**, choose **Sign in
to GitHub**, or **Check GitHub access** if the VM already has a saved login.
The panel confirms when GitHub accepts the VM login. Public releases also
work without signing in. Release imports use GitHub directly and work without
a checkout on this VM.

#### 3. Build VM

Save the same `build-writer` password under its client share destination. This
example installs Godot and Git LFS for a repository-owned build recipe.
Install matching export templates if the project requires them. Size the SSD
and memory for the project's build and SDKs.

```bash
basaltw credentials set build-writer --service smb --destination //192.168.20.44/incoming_write

basaltw setup server_dev 192.168.20.46/24 builder \
  --provision-on pve1 --base debian-13 \
  --name game-builder --hostname game-builder \
  --start-order 30 \
  --cores 4 --memory 4G \
  --storage root local-lvm 64G --disk-ssd root \
  --ssh-access-source 192.168.20.10/32 --ssh-access-source 192.168.20.12/32 \
  --mount-smb /mnt/build-exports 192.168.20.44 build-writer incoming_write / \
  --publishing-client --godot --git-lfs --git-access read \
  --repo https://github.com/example-team/example-game.git
```

Setup clones the game into `~/repos/example-game` for `builder`. For a private
repository, save a builder-specific [GitHub credential](../agents/git-access.md#github)
and add `--gh --git-auth-credential NAME`. As `builder`, run `git fetch origin
--tags` in the checkout when preparing a new release, then build the intended
tag or commit. Wrap the game's recipe with [`basaltw publish build`](#connect-the-build-recipe-to-publishing).
The storage VM files completed submissions into
the publisher's read-only share.
Set **Shared ZIP directory** to `/mnt/publishing-inbox/example-game-web` in the
panel, then schedule automatic preparation or choose **Prepare latest shared ZIP**.

#### Optional Gogs mirror

Add Gogs to the storage VM if you want a local copy of the Git repository or
use Gogs for Git LFS. Basaltwater can provision Gogs and configure HTTPS trust
and credentials on the VMs that use it. Keep GitHub as the builder's `origin`
and the publisher's release source. See [optional Gogs setup](game-publishing-operations.md#connect-to-an-optional-gogs-mirror).

### Sign in to the panel and storefronts

If the browser needs to trust a VM-local CA, obtain the public certificate
over the VM's verified SSH connection and follow the
[client CA guide](../services/client-ca-trust.md#obtain-and-verify-the-public-certificate)
before entering credentials. Open the HTTPS panel using the setup username
and panel password, then go to **Publishing → Accounts**.

- **itch.io**. Select **Open itch.io API keys in a new tab**, generate a key for this
  VM, then paste it into the panel and select **Verify and save key**. The key
  carries the account’s API permissions. **Authorize Butler in the browser**
  is also available if you prefer the publishing-scoped Butler credential.
- **Steam**. Enter the build account's sign-in name, then complete the password
  and Steam Guard prompts as they appear.

Steam and Butler sign-in prompts and results update automatically. Keep the
panel tab open while you authorize Butler on itch.io. The panel saves sessions
on that VM.

**Remove saved session** also deletes the storefront’s saved API key on this
VM, including the Steamworks publisher key for Steam. It pauses that
storefront’s local and shared build schedules and cancels their queued work.
GitHub release schedules continue. See [account recovery](game-publishing-operations.md#tool-installation-and-account-recovery)
for terminal sign-in and session removal.

## Configure a project and completed builds

Once you have a project, expand **Add project or destination** on the
Projects screen to find the import and creation options.

For a private GitHub project, open **Publishing → Runners** to
[register runners and distribute builds](publishing-runners.md).
Use **Build requests** to check the exact run and open the release
for review. Existing workflows can still supply completed archives
without registering runners.

### Start with GitHub

1. Open **Publishing → Projects → Import from GitHub** after signing in under
   **Git & credentials**. Search the VM account’s repositories or paste a
   GitHub URL. **Import selected repository** or Enter on a single match
   opens setup directly. For a pasted URL, use **Import project**.
   Reimporting a configured repository opens its existing project.
   To connect a project you already organized, choose
   **Project settings → Link a GitHub repository**.
2. If the repository has a publishing plan,
   review its mappings and apply them. Otherwise choose the itch.io projects
   and Steam apps. Check the platforms to include and confirm the suggested
   archive for each. Uncheck a platform to skip it. For Steam, enter the
   depot for each desktop build that goes to the selected app. Add the
   restricted itch.io playtest page and Steam beta in the same form.
   With a saved Steamworks API key you can look up the apps and their
   non-default branches. You can also enter the IDs and branch names directly.
   A Steam beta without an itch.io testing page gives you an
   [itch.io first release](#publish-on-itchio-first). An itch.io testing page
   also needs the Steam beta. Leave both blank for a Default-only release.
   Set the testing page to Restricted on itch.io before sending files to it.
   If GitHub becomes unavailable, **Retry release lookup** keeps the setup
   choices for that tag. **Use latest release** checks the choices against
   the current release instead. **Save and open releases** opens the tag
   used for setup. Uploads need their own approval.
3. For subsequent releases, choose **Open GitHub releases** on the project.
   Select a release in the list to see its steps in order. Each step names
   who gets the build, what changes on the storefront and which files it uses.
   By default, the release includes both editions where configured. To update
   a single edition, change **Include**, then select **Show destinations**.
   Follow the links beside missing archives, account warnings or unfinished
   uploads. **Prepare** fetches the files for the first step and uploads
   nothing. You approve the uploads of each step separately. After a step
   finishes, use **Continue to** to open the next one. Switch Steam branches
   in Steamworks when prompted and verify or record the new BuildID.

### Follow and repeat a project release

**Projects** shows the last recorded versions on Testing and Default.
A newer attempt appears separately with a link to resume it. Open a project
for the individual channels and Steam branches. **Recorded** means an upload
or branch switch was logged. **Verified** reflects the storefront response
at the last check. Open the storefront to confirm what players see now.
For a Steam playtest, select the testing branch under **Properties → Betas**
before launching.

The numbered steps at the top of a release show what is done, what to do now
and what comes next. After Testing finishes, **Test this release** groups
each itch.io page with its channels and lists the Steam apps, branches and
BuildIDs to try. **Copy page link** copies the itch.io URL. Anyone opening
a restricted page still needs access. Use **Check all itch.io uploads** to
refresh the current stage across editions, or **Check itch.io status** for
one upload. These checks never upload files or switch branches. Expand
**Upload receipts and storefront checks** for individual channels, BuildIDs
and history. If a check fails, the panel keeps the earlier observation in
history. Check the channel manually or retry before relying on the result.
For a shared release, record Steam switches in the shared review.

After playtesting, choose **Continue to Default** to compare versions.
The comparison uses the latest local receipt for each channel and Steam
branch, including standalone uploads. If another build lands on one of those
destinations while approval is open, review the updated comparison before
approving again.
Preparing Default and approving its uploads are separate steps. After the
release, check the Default pages and opt out of Steam betas before launching.
If Testing or Default settings change during review, open **Review this
version** to check the new destinations and files. Adding Testing also
invalidates an open Default-only approval. If itch.io reports another build
on a Testing channel, choose **Review this version → Restart Testing**.
Use the same steps if Basaltwater records a newer upload to that channel
or a different BuildID on the same Steam testing branch. The panel checks
its local records again before it prepares Default. Changes made outside
Basaltwater may only be visible on the storefront.
Approve the new uploads and playtest again before preparing Default.

For updates, expand **Release notifications** on a GitHub project. Choose
**Check now** for one lookup or **Turn on hourly checks** to keep checking
while the project is active. The worker reads recent release metadata only.
The panel links to unreviewed releases with build archives, including a newer
prerelease when available. Checks pause while archived. **Turn off checks**
clears the saved notice. A preparation schedule is a separate feature.

The current action appears at the top of the project. **Release history**
groups earlier reviews by version. Open a review to
resume an interrupted upload. **Past release** keeps the original receipts
when a newer build is recorded on a Default destination. Choose **View
current destinations** to see the latest recorded versions.
To publish an earlier completed Default version
again, choose **Review this version → Republish this version**. Confirm the
files and storefront settings, then prepare again. This requires the original
sources to remain available. For local exports, restore the original completed
build first. A new review preserves the previous receipts. Approve each stage
again. itch.io needs another upload and Steam needs a new branch switch for
the existing BuildID.

**Activity** collects project releases, prepared builds, upload history,
Steam releases, build jobs and GitHub receipts. Use **Accounts** for sign-in
and **Tools** for schedules and writing.

### Publish on itch.io first

You can release on itch.io, check the build there and then send the same
files to Steam. Use this if you have no restricted itch.io page for testing.
The release runs in this order.

1. **itch.io.** Uploads to your public page. Players there get the build as
   soon as you approve, so GitHub prereleases cannot start here.
2. **Testing.** Uploads one Steam build. Set it live on the testing branch
   and on the version branch, if you use one.
3. **Your playtest.** Play the Testing build before you continue.
4. **Default.** Keeps the outgoing release on `previous`, then switches
   Default to the build you tested. Nothing is uploaded to Steam again.

New projects use this order when you enter a Steam beta branch and leave
the itch.io testing page blank. For an existing project, open a release or
**Project settings**, expand **Publish itch.io first** and select **Add the
itch.io step**. Channels on Default move to the new step and Default keeps
its Steam settings. Saving uploads nothing. Review a release you already
started again after this change.

In a version 2 plan, set `testing_branch` and leave out `testing_game`.
Reimporting such a plan moves its channels from Default to the itch.io step.
In a version 1 plan, name the track with the channels `itch.io`, or
`Demo itch.io` for the demo.

### Add Testing to a Default-only project

Open **Publishing → Projects**, choose the project and expand **Add Testing
track**. You can also do this from **Project settings** or while reviewing
a release, including a GitHub prerelease.

- For itch.io, enter a separate game URL or `owner/game` for testers. Set
  its visibility to **Restricted** on itch.io before uploading. The panel
  copies the channel names and build settings from Default. Use separate
  pages for the full game and demo if both have browser builds.
- For Steam, enter the exact beta branch name you set up in Steamworks.
  Testing reuses the app and depots from Default.

Select **Create Testing track**. If the project includes a full game and a
demo, you can create both tracks together. Default stays unchanged. The
panel saves the configuration without uploading anything. If you started
from a release, the panel returns to the same tag and edition for review.

### Manage tracks and destinations

Use **Project settings** and **Manage release tracks and channels** for
existing custom channels, other release tracks, and destination-specific
settings. The configured publishing disk is used for new destinations if
available. Adjust archive storage in the individual destination settings.

When the list has more than one entry, search projects and standalone
destinations by name, repository, track, storefront, channel, Steam AppID,
or depot ID. Combine terms to narrow the list, for example `Steam 123456`.
Each track links directly to its destinations. Open a destination
to prepare a build for one storefront or go to **Destination settings** to
change its build source and archive options.
To change a saved storefront target, unlink it from its tracks first or add
the new target as a separate destination. Use **Open recent rollout** on a
track to return to its latest review or upload.

### Keep publishing mappings in the repository

Add `.basaltwater/publishing.json` to the repository’s default branch. Version 2
lets you declare each build archive once and use it across both audiences and
storefronts. For example, a Windows full game and browser demo can use this
configuration.

```json
{
  "version": 2,
  "builds": {
    "windows": { "archive": "game-win-{tag}.zip" },
    "demo-web": { "edition": "demo", "archive": "game-demo-web.zip" }
  },
  "itch": {
    "game": "studio/game",
    "testing_game": "studio/game-playtest",
    "channels": { "windows": "windows", "demo-web": "demo-web" }
  },
  "steam": {
    "full": {
      "app": "1000000",
      "testing_branch": "testing",
      "version_branch": "v{major}.{minor}.x",
      "stable_line": "1.2",
      "depots": { "1000001": "windows" }
    }
  }
}
```

Preview a full-game plan with `basaltw manifest init-publishing --dry-run`.
Supply itch.io pages and channels, a Steam AppID and depots, or both. Use
`--testing-branch` for the existing Steam beta and `--version-branch` for
the version branch rule. Before importing either plan version, run
`basaltw manifest check --tag v1.2.3 --assets-dir dist` in the repository.
Use your own tag and archive directory. See the
[local release checks](../agents/project-manifests.md#check-release-assets-locally)
for a complete example. The check works without credentials or VM access.

Set `itch.demo_game` and `itch.demo_testing_game` to use separate pages for
the demo. A `steam.demo` entry uses the demo’s own AppID and desktop build.
With a Steam testing branch and no itch.io testing page, releases
[start on itch.io](#publish-on-itchio-first). Leave out both for a
Default-only release. If a project uses testing, configure coverage for every
Steam depot that will go live.

### Keep the previous Steam release

Every Steam Default track keeps the outgoing release on a branch named
`previous`, so you and your players can go back if a new release has a
problem. Create that branch in Steamworks once. No plan setting is needed.

Before each Default switch, the release page asks you to set the build that
is on Default now live on `previous`. It shows the BuildID when the panel
recorded the last switch. Select **Verify previous** to check it through the
Steamworks API, or enter the BuildID yourself. For the first release on an
app, record that Default had no earlier build. The Default switch unlocks
after this step. Repeating the release that is already on Default skips it.

Change the name in the Default track settings or with `previous_branch` in
the repository plan's Steam entry. An empty value turns the step off. The
branch must differ from Testing, Default and the version branches.

### Keep Steam version branches

Both version fields in the example are optional. In Git or GitHub setup or the
Default track settings, expand **Steam version branches**. Choose the branch
format and optionally limit Default to one major.minor line. A release tagged
`v1.2.3` or `1.2.3` resolves to `v1.2.x` with the example rule. Choose
`{major}.{minor}.x` to omit the prefix. Testing must have a separate name.
Tags outside the stable line or without a numeric three-part version can
still go to Testing when configured. They cannot advance to Default.

1. Open a release and select **Check live Steam branches** with a saved
   Steamworks publisher API key, or check Builds & Betas in Steamworks.
   Verify access to Testing. Create any missing branch in Steamworks.
2. Upload once to Steam. Set the new BuildID live on the Testing and version
   branches in either order, then verify or record each switch. Players who
   chose the version branch get the build at this point.
3. After playtesting, continue to Default. Put the outgoing build on
   `previous`, then switch Default manually in Steamworks and verify it.
   Without a Testing branch, switch the version branch before Default.
   Each step has its own record. The project overview lists the recorded
   BuildIDs. Older version branches stay on their builds.
4. To open the next line, change `stable_line` and reapply the plan, or
   edit the Default track. Start a fresh release review after changes.
   To disable the rule, turn it off and clear the line in track settings
   before importing a plan without it.

### Individual tracks

Version 1 plans can still describe individual tracks and storefront targets. In
Publishing, open the GitHub-linked project and choose **Project settings →
Import repository publishing plan**. Load the plan using the VM’s GitHub
account, review the storefront targets and archive patterns, and select
**Apply publishing plan**. Then use **Choose GitHub release** on the track.
Upload approval and the Steamworks switch happen after build preparation.

```json
{
  "version": 1,
  "tracks": [
    {
      "name": "Testing",
      "itch": [
        { "target": "studio/game:web-testing", "archive": "game-web.zip" },
        { "target": "studio/game:windows-testing", "archive": "game-win-{tag}.zip" },
        { "target": "studio/game:linux-testing", "archive": "game-linux-{tag}.tar.gz" }
      ],
      "steam": {
        "app": "1000000",
        "branch": "testing",
        "depots": { "1000001": "game-win-{tag}.zip", "1000002": "game-linux-{tag}.tar.gz" }
      }
    },
    {
      "name": "Demo Testing",
      "edition": "demo",
      "itch": [{ "target": "studio/game:demo-windows-testing", "archive": "game-demo-win-{tag}.zip" }],
      "steam": {
        "app": "2000000",
        "branch": "testing",
        "depots": { "2000001": "game-demo-win-{tag}.zip" }
      }
    }
  ]
}
```

Use the exact release asset filename or a pattern with `{tag}` (such as
`v1.2.3`) or `{version}` (`1.2.3`). Use `"unwrap": true` on an itch.io
channel or Steam app to strip an outer archive folder, and `"hidden": true`
on an itch.io channel to create it as hidden. Edition defaults to `full`.
A plan can define up to eight tracks, with up to six itch.io channels and
one Steam app with up to eight depots per track. Tracks may share the same
Steam app across branches within an edition if the depot mappings match.

Reimport a changed plan to add tracks or destinations and update archive
mappings. Include every track that shares a Steam app when changing its
archive settings. Existing storage and attestation settings are kept. To remove or
replace a destination, or change a Steam branch or depot IDs, review the
existing track and destination settings in the panel first. Sign in under
**Accounts** to supply the Steam build account for new apps, or enter its
name when reviewing the plan. Keep sign-in details on the VM.

### Configure demo releases

Include demo archives in the same GitHub release as the full game. Name files
with both the edition and platform, such as `game-demo-web.zip`, or declare
their role in the repository plan. The release review can send both editions
together. For a demo uploaded under a dedicated GitHub tag, choose **Demo**
under **Include**.

- **itch.io downloads.** Give the demo its own channels, such as `demo-windows`
  and `demo-linux`. After the first approved upload, mark each demo download
  in the itch.io **Edit game** screen. Use a separate itch.io project for a
  demo browser embed alongside the full game’s embed.
  [itch.io demo and upload settings](https://itch.io/docs/creators/getting-started#uploading-your-game)
- **Steam.** Use the demo’s AppID and depots set up for the full game in
  Steamworks. The demo has its own branch and Steamworks switch.
  [Steamworks demo setup](https://partner.steamgames.com/doc/store/application/demos)

### Start with a storefront or completed build

Under **Publishing → Projects → Add a standalone destination**, select **Add from itch.io**.
Use **Find my itch.io projects** with a saved itch.io account API key, or paste your game’s URL with
a Butler browser login. Choose an existing channel to reuse it or enter a new
channel name. Add a build source and use **Review destination** to verify the
channel and source before saving. The panel creates a destination ID for you
and links to the saved destination if you choose a channel you already configured.

Choose **Configure itch.io manually** or **Configure Steam manually** to enter `owner/game:channel` for itch.io,
or the AppID, DepotID and build account for Steam. Use a test destination for
the first upload. With a publisher API key saved, **Find Steam apps** fills
the AppID from Steamworks. For one app build spanning several depots,
open **Multiple Steam depots**, enter **Additional Steam depot IDs** and choose one archive per depot from
the same GitHub release. See
[multi-depot considerations](game-publishing-operations.md#configure-a-project-and-completed-builds)
if your releases require several depots in one build.

Select **GitHub releases** or **Local or shared builds** to add a build source.
The panel generates the destination ID unless you enter a **Custom destination ID**.
If a custom ID is already taken, choose another ID in the same form.
The existing destination stays unchanged. After a failed save, review your
entries before retrying. The panel clears repository URLs containing credentials
or query parameters. If a release track changed in another tab, the panel
shows the latest saved settings so you can review them before editing again.

### Manage standalone destinations

Under **Publishing → Projects → Standalone destinations**, choose **Manage**
beside the app or channel. You can also open the destination and choose
**Destination settings**. Edit its name, target or build sources, then select
**Save changes**. For a destination linked to a project, use the track links
in settings to unlink it from every release track before archiving or removing it.

- **Archive destination** hides it from active lists and new track choices.
  It preserves builds and history. Pending work and schedules continue, so
  use **Manage preparation schedule** to pause automatic checks if needed.
  Open **Archived destinations** on Projects and choose **Restore destination**
  to bring it back.
- **Remove destination** is available only for unused destinations. Check
  the target, select the confirmation box and choose **Remove destination**.
  This permanently deletes the saved configuration on this VM. Storefront
  apps, channels, repositories and build files stay intact. A destination
  with saved activity, even a removed schedule, can only be archived.

### Set up browser play and downloads on itch.io

Choose a separate destination and build archive for each delivery format.
For example, one GitHub release could contain the following archives.

| What players get | itch.io channel | GitHub release asset |
| --- | --- | --- |
| Play in the browser | `owner/game:web` | `game-web.zip` |
| Windows download | `owner/game:windows` | `game-windows.zip` |
| Linux download | `owner/game:linux` | `game-linux.zip` |
| macOS download | `owner/game:mac` | `game-mac.zip` |

**Browser play.** Package the web export with a lowercase `index.html` at the
archive root, alongside its JavaScript, CSS, and assets. Use relative paths
with matching filename case. If GitHub packages everything inside one wrapper
directory, enable **Remove the outer archive folder** so `index.html` ends up
at the root of the prepared build. The option is available under **Advanced
destination settings** when adding a GitHub destination. Basaltwater unpacks
the archive and Butler uploads its contents. [itch.io’s HTML5 guide](https://itch.io/docs/creators/html5)

After the first upload finishes processing, choose **Finish browser setup**
on the project or open the latest web upload in **Publish history**. This
also works for a game you uploaded before the checklist was available.

1. Choose **Edit game on itch.io**. The panel looks up the exact game in
   your itch.io account. If the dashboard opens instead, pick the game
   shown in the checklist and select **Edit game**.
2. Set **Kind of project** to **HTML**, mark the indicated upload **This
   file will be played in the browser**, choose an embed size or fullscreen
   launch, and save.
3. Select **Play on itch.io**. Check that the game loads and that controls
   and assets work. Return to the panel, tick the playtest box and select
   **Confirm browser play**.

The confirmation records the operator, time and version in Basaltwater.
It does not edit itch.io or approve a release. Later uploads to the same
channel keep the setup record. Expand **Browser setup confirmed** to
review the steps or record a newer playtest. Confirm a separate Testing
page independently. Switching the browser embed to another channel on
the same page replaces its previous setup confirmation.
[Butler’s browser setup](https://itch.io/docs/butler/pushing.html#html-playable-in-browser-games)

**Downloads.** Package each platform’s runnable build and all the files it
needs. For Electron, use the packaged desktop output for the target OS. To
offer browser play as well, build a separate web export that runs without
Electron. Use **Downloadable** for a download-only page. If the page also
embeds a web build, use **HTML** and leave the desktop uploads available as
downloads. Verify each upload’s platform tag in **Edit game**, then download
and launch a copy as a player on the target OS.
[Butler channel names](https://itch.io/docs/butler/pushing.html#channel-names)

**Testing.** To keep a browser playtest available alongside the public embed,
use a separate **Restricted** itch.io project, for example
`owner/game-playtest:web`, and link that destination to your **Testing**
track. An itch.io page has one active browser embed. For desktop builds on
the same page, a separate channel such as `windows-test` gives the build its
own download slot. Use a Restricted project when only approved testers should
have access. A channel name sets the upload slot. **Create a new channel as
hidden** hides the first upload from players until you unhide it in **Edit
game**. Clear **Create a new channel as hidden** in the panel before updating
that same channel. Manage continuing visibility on itch.io.
[Browser build separation](https://itch.io/t/974405/does-itch-support-experimental-branches-for-the-playable-web-version-cause-i-cant-seem-find-it)
[itch.io access controls](https://itch.io/docs/creators/access-control)
[Butler hidden channels](https://itch.io/docs/butler/pushing.html#appendix-f-pushing-to-a-hidden-channel)

### Start with another Git host

Choose **Publishing → Projects → Import from Git**. This connects one
finished build to itch.io, Steam, or both. The panel does not clone or
compile the repository.

- For a local Git checkout, enter its absolute path on the publishing VM.
  Register the export with `basaltw publish complete` as shown below.
- For a remote repository, enter its credential-free HTTPS URL and the
  directory where the publishing VM can read the finished ZIP and its
  completion record. The URL identifies the project. The builder supplies
  the files, for example with
  `basaltw publish archive-complete /srv/builds game.zip v1.2.3`.

Enter the public itch.io project and the channel that matches the build,
or expand **Publish to Steam** and enter the app and depot. For Testing,
add a separate restricted itch.io project or a Steam beta branch. Review
the destinations and save. Choose the completed version and follow the
same Testing and Default approvals as for GitHub. Keep the export available
through both stages. If its contents change, give it a new version and
repeat Testing.

### Manage old and test projects

In **Projects**, open **Settings** beside a project. **Archive project**
hides it from the active list. Restore it from **Archived projects**.
Archiving keeps all history, destinations and queued work. Pause any
unwanted preparation schedules under **Tools → Preparation schedules**.

For an unused project, review the listed tracks and destination settings,
check the permanent removal box and select **Remove project**. This removes
those panel entries together. It leaves repository files and storefront
pages alone. Once there are runner registrations, build requests,
linked builds, schedules, drafts or releases,
use archive to keep the records accessible.

### Import a completed local or builder export

Point **Completed export directory** at the directory that contains the
completion record, or use **Local project checkout** for a local project.
For example, after the export finishes under `exports/web`, register it on
the VM that holds the export.

```bash
basaltw publish complete ~/repos/example-game exports/web v1.2.3
```

Set the panel directory to `/home/agent/repos/example-game` for this example
and choose **Prepare completed build**. Basaltwater keeps a private copy of
the files it prepared. To see progress while a local recipe runs, use
`basaltw publish build-local . exports/web v1.2.3 -- ./scripts/export-web`
from the project checkout.

### Import a shared build ZIP

Set **Shared ZIP directory** to the mounted directory where the handoff will
place `publishing-archive.json`. You can save this setting before the first
handoff. Select **Prepare latest shared ZIP** once a build arrives. The review
pins the archive name and checksum. When you approve, the VM verifies and unpacks
that ZIP again, then clears its temporary working files after upload. Keep
versioned ZIPs on the share for later approval and retries. See the
[shared ZIP contract and handoff](game-publishing-operations.md#import-a-shared-build-zip).

### Import a GitHub release

Use a rollout to ship the same version to multiple itch.io channels or to both
Steam and itch.io. Each destination can use a saved archive mapping or an
archive selected for that release. A single Steam destination can serve
multiple branches. Give testing
and default builds separate itch.io destinations. Use a dedicated itch.io
project for a second browser embed, as described in
[the browser and download setup](#set-up-browser-play-and-downloads-on-itchio).

1. Under **Projects**, choose [Import from GitHub](#start-with-github) and add
   the storefront destinations to your tracks. **Testing** can use the Steam
   beta branch and itch.io testing channels. **Default** can use the same
   Steam destination, the `default` branch, and regular itch.io channels.
2. On the track, select **Choose GitHub release**. The panel shows which
   itch.io channel archives and Steam depot archives are available for each tag.
   Check the preselected itch.io archives and fill in any remaining choices.
   The panel suggests a file when its platform and edition match the channel
   and there is only one candidate. Steam depots without saved mappings and
   ambiguous platform matches need a choice. If a saved archive is missing,
   select a replacement for the release. Choose **Remember these archive
   mappings for future releases** to save the selections as filenames or
   version patterns. Change depot mappings for an app shared by multiple tracks
   in Destination settings or the repository publishing plan. If the tag is older,
   use **Find a release by tag**. Select **Prepare** for the release you want.
   Any completed local or shared builds in the track must
   match that version.
   Review the prepared builds and choose **Approve uploads** when ready. For a
   browser channel such as `web-testing`, the review checks for lowercase
   `index.html` at the build root before you approve.
   If an earlier upload needs reconciliation, open it from the warning on its
   destination card. The rollout updates after you record the outcome.
   If a retained archive is missing, choose **Restore reviewed archive from
   GitHub** on the destination card and wait for the rollout to update. Review
   and approve the remaining uploads once the archive is restored.
3. Follow each upload from the rollout page. itch.io processes its channel builds
   after upload. When a platform’s files are unchanged, approval still sends
   the new version to that itch.io channel so platforms stay in sync.
   If checks end while itch.io still shows a pending build or a
   different current build, use **Check itch.io again** on the rollout. If the
   check confirms a processing failure, choose **Record failed processing and
   allow retry**, then approve the remaining uploads. When the Steamworks
   switch is ready, use the exact BuildID shown
   on the rollout to set the chosen Steam branch live in Steamworks, then record
   the live BuildID in the panel. If the rollout asks you to verify an itch.io
   channel, check its current build before switching Steam. If the same Steam
   build was already uploaded for testing, the default rollout can reuse its
   BuildID.
4. After the testing rollout finishes, use **Continue to another track →
   Check Default archives** to bring the same tag to the Default track. Check
   its archives and approve that rollout separately. If the tag already has a
   rollout with the current Default track settings, the panel offers **Open
   Default rollout**. The release picker also links to existing rollouts.
   For a demo built from the same release, choose its track under **Continue
   to another track** as soon as the full-game rollout opens. Each track still
   has its own approval.

### Ship one GitHub release to itch.io

1. Under **Publishing → Projects**, open the game and choose **Choose GitHub
   release** on its itch.io track. You can also open a specific itch.io
   destination from the track and choose the release there. The first time,
   import the repository and add the destination as described in
   [Start with GitHub](#start-with-github).
2. Select the tag and verify the archive and the exact itch.io channel. For
   A Simple Snake Game, the repository is `bluehexagons/snake2d` and the browser
   build is `snake-web.zip`. On a picker with an archive selector, choose
   **Prepare build for review**. To ship web, Windows, and Linux builds
   together, choose **Add an itch.io platform channel** and enter the additional
   names together, for example `windows-testing, linux-testing`. Keep the
   existing channel for its current format so the next upload
   updates the same itch.io file. Open **Choose GitHub release** on the track
   and either select each archive or use saved mappings.
3. Wait for the review screen to show the prepared build. Confirm the version
   and channel, check the approval box, and select **Publish to itch.io**.
   If the track opened a rollout because its archive filename was already
   saved, select **Prepare** for the chosen tag and use **Approve uploads**
   on the rollout review.
   **Publish history** shows upload progress and itch.io processing status.
   After the first upload, follow
   [the browser and download setup](#set-up-browser-play-and-downloads-on-itchio)
   to configure player access.

The GitHub workflow must attach the archive to a published release. **Activity →
Build jobs** shows recent workflow runs and links to GitHub logs. To follow a
specific workflow, enter its filename from `.github/workflows` in **Destination
settings → GitHub Actions workflow**. Use **Find a release by tag** for older
tags or **Show all archives** when the recent list is truncated. For a multi-depot
Steam app, select one archive per depot from the same release.

The publisher uses the VM’s GitHub CLI login. If GitHub rejects the login
while you’re viewing a private release, open **GitHub sign-in** from the release
picker, choose **Reconnect GitHub**, and wait for the access check to finish.
Return to the picker and select **Try again** to keep the same release tag.
If GitHub accepts the login but the repository is unavailable, check the
repository’s access for that account. A fine-grained token needs Actions read
access to show runs in the panel and Contents read access for release imports.
**Prepared builds** links
to the release tag's commit and a matching Actions run when available.
Destinations can also require signed artifact attestations before preparation.
For versioned filenames and archives with an outer directory,
see the [GitHub import requirements](game-publishing-operations.md#import-a-github-release).
Open **Activity → GitHub release activity** to find the prepared builds, itch.io
channel receipts, and Steam upload and branch BuildIDs for a tag.

<a id="unattended-uploads-and-promotion"></a>

## Preparation schedules and manual publishing

1. In **Projects**, open the destination and choose **Schedule build preparation**
   to check regularly for a GitHub release, local export, or shared ZIP. A
   GitHub schedule skips an unchanged asset; the schedule card shows the last
   check, prepared version, and any issue to resolve.
2. Follow the link on the destination’s card in **Projects** to see the
   preparation in progress, review the prepared build, or return to its upload.
   You can open any retained build from **Prepared builds**. Verify the version
   and destination before approving it.
   Expand **Checksums and build details** to inspect the archive and checksums.
   For itch.io, **itch.io file comparison** shows added, changed, and removed
   files after you select **Compare with current itch.io build**.
   Use **View itch.io channels** on the destination screen to see
   current and pending BuildIDs for channels your Butler account can access.
   For Steam, expand **SteamPipe preview** to generate the manifests locally
   so you can check the build before uploading.
   Attach any required release-note review, check the approval box,
   then choose **Publish to itch.io** or **Upload to Steam**.
   If a GitHub preparation fails after the archive is pinned, use
   **Retry this archive selection** in **Recent preparations** when available.
   The retry checks the original archive identity and checksum again.
3. Approval opens the run in **Publish history** with its status and provider BuildID.
   Use **View upload status** when the same files and version already have an
   upload for the itch.io channel. A different version requires fresh approval.
   Steam can reuse an upload of identical files across versions.
   If Butler stops before upload because it has no saved session, follow the
   sign-in link in the run, then return to the same prepared build for a fresh
   approval.
   Basaltwater follows processing after a successful itch.io upload. Use
   **Check this BuildID on itch.io** to check again. If an
   upload needs reconciliation, inspect the storefront before recording the
   outcome or approving another upload.
4. For Steam, save a publisher API key under **Accounts → Steamworks API**.
   The upload receipt in **Publish history** shows the beta branch picker if the
   panel checked the app's branches recently. Otherwise, select **Load Steam beta
   branches**. Choose a branch and select **Review beta promotion** to check the
   live and proposed BuildIDs, then approve the exact change under **Steam releases**.
   If the review expires or the branch changes before promotion, select **Check
   branch again** on the release card and review the refreshed BuildIDs. If a
   promotion needs reconciliation, follow the link from the upload receipt and
   select **Check live BuildID on Steam**. Use **Steamworks Builds & Betas** for
   default branch releases and rollbacks, then record the live BuildID in the panel.

Preparation, previews, upload, beta promotion, and requested itch.io checks update
automatically while the panel is open.

See [schedule behavior, channel promotion, and recovery](game-publishing-operations.md#preparation-schedules-and-manual-publishing).

## Write, translate, review and publish posts

Open **Tools → Writing and translations** to import drafts, review the final text for each
language and destination, and open the provider's editor. The panel tracks the
handoff and the published URL you record.

For a scheduled handoff, include a time zone, for example `2027-03-12T16:00:00Z`.
Leave the time blank for a manual handoff. If validation fails, correct the
reopened form before leaving the page. Check for any redacted text. The
panel only saves the draft after a successful submission, and it still
requires human review. See [release writing and bundled
notes](game-publishing-operations.md#write-translate-review-and-publish-posts).

## State, limits and recovery

Keep the VM's publishing ledger and provider state on its local SSD. Back up
the publisher's SSD for history and any HDD or share holding retained archives.
If you run Gogs, use a consistent backup for SQLite,
repositories, and LFS. See [publishing limits and recovery](game-publishing-operations.md#state-limits-and-recovery)
and [Gogs maintenance](../services/gogs-maintenance.md).

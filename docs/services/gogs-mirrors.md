# Gogs mirrors and dedicated VMs

[Topic index](gogs.md)

## GitHub primary with a local Gogs mirror and LFS

Keep GitHub as the canonical fetch source. Both servers receive Git commits
and LFS pointers. Only Gogs receives the asset contents. Use a clean worktree
on local storage with Git LFS installed and GitHub HTTPS access working.
Start from a clone with the source assets available when seeding a new server.

### First private repository

Choose a Gogs account and create a personal access token in Gogs. For an
internal CA or self-signed HTTPS service, obtain the public PEM through an
authenticated channel and check its fingerprint with the operator. Keep it at
a stable path outside the checkout or inside the clone's `.git` directory.
Omit `--ca-cert` for a server already trusted by the system. Basaltwater checks
the PEM and scopes Git trust to the HTTPS origin in this clone. The server
certificate must match the hostname or IP in the clone URL.

Preview the work from the existing GitHub clone. These examples use fictional
accounts and hosts. The two repository owners can differ.

```bash
basaltw gogs repo-configure ~/repos/project \
  --github-url https://github.com/team/project.git \
  --gogs-url https://git.example.com:3000/alice/project.git \
  --ca-cert ~/.config/git/gogs.pem --keyring --create-private \
  --seed --default-branch main --verify --dry-run
```

Review the planned Git commands and server steps, then repeat without
`--dry-run`. The preview stays offline and skips prompts, keyring access and
configuration writes. Treat its output as private because it includes paths
and URLs. With only the two URL flags, the command configures the clone locally.
Each additional step is optional.

1. `--keyring` uses `git-credential-libsecret` and an unlocked desktop keyring.
   Basaltwater looks up the HTTPS host, port and account, asks for a missing
   token with hidden input, verifies the account and checks the private
   repository before saving the token. A different saved token stops setup.
   The account defaults to the Gogs owner. Use `--username` for a collaborator
   with push access to an existing repository. Without `--keyring`, server setup
   asks for a token and Git operations use existing Git credential helpers.
2. `--create-private` creates an empty, private repository under the authenticated
   user's account if missing. Existing destinations must be private, writable
   and able to receive pushes. Gogs's built-in pull mirrors cannot be used here.
3. `--seed` fetches the branches and tags advertised by GitHub, uploads their
   reachable LFS history and creates missing refs on Gogs in one atomic Git push.
   Each new ref must still be absent at push time. Local-only revisions stay
   local. Extra or conflicting Gogs refs stop seeding. Reconcile those refs
   manually before retrying. An upload can leave LFS objects on the server
   even if the Git push fails. Setup never pushes to GitHub.
4. `--default-branch main` selects an existing or just-seeded Gogs branch. When
   a change is needed, Gogs requires a web login for the branch settings form.
   The command asks for the account password separately, uses an in-memory
   session, attempts logout and checks both Git HEAD and the Gogs setting. The password
   is never saved. For two-factor login or an incompatible form, set the
   branch in Gogs repository settings and rerun.
5. `--verify` performs the recovery check below.

For automation, pipe a single line from a private secret source with
`--token-stdin` or `--password-stdin`. They are mutually exclusive. Supply
the password this way when a verified token is already in the keyring. Never
put secrets in URLs, command arguments, configuration files or documentation.

### Local configuration and new clones

The command installs the local LFS hook, keeps GitHub as `origin`, adds
`gogs` and gives `origin` both push URLs. It sets `lfs.url` and `lfs.pushurl`
in the clone's shared Git config and disables LFS remote auto-detection and
fallback searches. Linked worktrees share this configuration. Only use
`--write-lfsconfig` for a deliberately shareable endpoint. Committing that
file publishes the server name and repository path. A pre-existing file is
left intact in local mode, so review it separately before publishing.

One subsequent `git push origin` sends Git refs to both servers and uploads
assets to Gogs. Use `--no-combined-push` when Git refs should be pushed to the `gogs` remote
separately. In either mode, the selected mirror remote's explicit push URL is
reset in the repository's local config to its Gogs URL, including when using a
custom mirror name. Combined pushes are not atomic: after a failure, inspect
refs on both remotes before a deliberate retry because one may have advanced
while the other did not.

For a new GitHub clone, delay LFS downloads until Gogs is configured.

```bash
GIT_LFS_SKIP_SMUDGE=1 git clone https://github.com/team/project.git ~/repos/project
basaltw gogs repo-configure ~/repos/project \
  --github-url https://github.com/team/project.git \
  --gogs-url https://git.example.com:3000/alice/project.git \
  --ca-cert ~/.config/git/gogs.pem --keyring
git -C ~/repos/project lfs pull
```

Use repeatable `--track` patterns for irreplaceable binary source assets such
as `--track 'art/source/**' --track '*.blend'`. Keep generated derivatives,
exports, installers, rebuildable executables and dependencies out of LFS.
Review and commit the intended `.gitattributes` changes separately. Tracking
does not convert old commits, stage files or migrate existing binaries.

### Verify a restore

```bash
basaltw gogs repo-verify ~/repos/project --json
```

The verifier compares every published branch and tag object ID, checks Gogs
HEAD against GitHub's default (or `--default-branch BRANCH`) and makes a
shallow Gogs clone with a fresh LFS store. It pulls the default revision's
assets, checks Git LFS pointers and objects and independently hashes every
restored file. Allow temporary space for both the downloaded objects and
the checkout. The temporary directory is removed on success and handled
failure. Use `--mirror-remote NAME` on both commands for a custom remote.
This checks the selected snapshot. Keep separate backups for history,
other branches, the Gogs database and server configuration.

Both commands default to text. `--json` returns one schema version 1 object
with `ok`, `stage`, `effect` and `completed`. A successful restore reports
`verification.branch`, `revision`, `branches`, `tags` and `lfs` within
`verification`. Compare `verification.revision` with the release commit
before relying on a restored checkout. The LFS counts distinguish paths,
unique objects and bytes across unique objects. Failures include `issue`
and `error`. Inspect completed steps and both remotes before rerunning after a
partial or uncertain result. Exit codes are 0 for success, 2 for invalid
input, 124 for timeouts and 1 for other handled errors.

### Configuration checks

Git LFS follows `core.hooksPath` even during a local install. Setup stops
before authentication if the hooks directory points elsewhere or the LFS
hooks are linked to other files. It checks existing scripts on temporary
copies using the installed Git LFS version. If you manage custom hooks,
use `git lfs update --manual` to review the integration instructions and
configure that clone manually. Preserve hooks shared with other projects.

Before applying changes, the command validates the repository's local Git config
target and checks the origins of effective `remote.origin.url`,
`remote.origin.pushurl`, and the selected mirror's `remote.<name>.url` and
`remote.<name>.pushurl` values. Stale multiple push URLs stored directly in that
local config can be repaired.
An inherited fetch URL is allowed only when it exactly matches the intended
fetch URL. Inherited push URLs are allowed only when they exactly match the
destinations selected for that remote in this push mode. An unexpected
inherited destination stops configuration before repository actions; the helper
does not rewrite global, system, included, or per-worktree config. Matching
inherited URLs remain effective.

For an existing remote with a local or enabled per-worktree config entry,
including entries in local config includes, the helper replaces its local fetch
URL with `git config --replace-all remote.<name>.url`. This updates multiple
local URL values and preserves fetch refspecs and other remote settings,
including on fetch-only remote definitions. When a remote exists only in global
or system config, the helper uses `remote add` to create the local remote and
its fetch refspec. Matching inherited URLs do not make it appear to be an
existing local remote. Before authentication or configuration, the helper
resolves both URLs and the LFS endpoint offline. It refuses matching Git URL
rewrites, disabled certificate verification and `remote.<name>.mirror` mode.
Explicit push URLs take precedence over Git's `pushInsteadOf` fallback.

A nonempty `GIT_CONFIG` environment override stops configuration before Git is
run because it can redirect config writes away from the validated local target.
The command leaves that environment variable and its file unchanged.

The command also checks effective `lfs.url` and
`lfs.pushurl` settings, `.lfsconfig`'s upload URL, and endpoint settings for
`origin` and the selected mirror. A failed or malformed config query, or an
invalid endpoint or one that points somewhere other than the requested Gogs LFS
endpoint, stops configuration before any repository actions. Endpoint-conflict
diagnostics do not print configured endpoint values. Matching endpoints are
accepted. Local mode also checks the download URL in `.lfsconfig`. Only
`--write-lfsconfig` replaces it. Remote-specific
endpoint mismatches are rejected conservatively to avoid relying on Git LFS
version-specific precedence; for example,
`remote.origin.lfsurl` may not override the selected download endpoint in the
installed Git LFS version. Review and correct an intentional mismatch yourself
before retrying. Preview and apply both reject embedded URL credentials,
non-HTTPS URLs, unsafe config targets and known remote worktree filesystems.

## Dedicated mixed-media VM

For a modest internal Git and file server, keep the operating system on the
SSD and give Gogs, cluster storage, and user storage separate HDD-backed data
disks. Addresses, host/storage names and accounts below are fictional; size the
disks for your workload. Save the placeholder Samba credentials without putting
passwords in the setup command or shell history:

```bash
basaltw credentials set gitadmin --service gogs --destination 10.23.0.40
basaltw credentials set cluster --service samba --destination 10.23.0.40
basaltw credentials set alice --service samba --destination 10.23.0.40
basaltw credentials set bob --service samba --destination 10.23.0.40

basaltw setup server_web 10.23.0.40 gitadmin \
  --provision-on pve1 --name git-1 --image-storage local \
  --memory 2G --balloon-min 1536M --cores 2 \
  --storage root local-lvm 32G \
  --disk-ssd root --disk-discard root --disk-backup root \
  --storage git-data bulk-lvm 256G \
  --storage-mount git-data /srv/gogs ext4 empty \
  --no-disk-ssd git-data --disk-discard git-data --disk-backup git-data \
  --storage cluster-data bulk-lvm 256G \
  --storage-mount cluster-data /srv/cluster ext4 empty \
  --no-disk-ssd cluster-data --disk-discard cluster-data --disk-backup cluster-data \
  --storage user-data bulk-lvm 512G \
  --storage-mount user-data /srv/shares ext4 empty \
  --no-disk-ssd user-data --disk-discard user-data --disk-backup user-data \
  --swap-mode auto \
  --swap-zram fast 512M priority=200 algorithm=zstd \
  --swap-file root /swapfile 2G priority=50 \
  --swappiness 20 \
  --access-source 10.23.0.0/24 \
  --gogs :3000 /srv/gogs --gogs-source 10.23.0.0/24 \
  --samba --samba-source 10.23.0.0/24 \
  --share write cluster /srv/cluster cluster \
  --share write users /srv/shares alice,bob
```

Replace the example IP and trusted LAN before running it. The setup user
`gitadmin` becomes the initial Gogs administrator; the separately managed
`git` system account remains reserved for Git-over-SSH. The hostless Gogs mode
serves plaintext HTTP only to the source-restricted private network. Use an
internal hostname with `--ssl` instead when traffic crosses an untrusted
network.

The three example data disks total 1 TiB; retain pool headroom for other guests
and later planning. Two vCPUs and a 2 GiB maximum
with a 1.5 GiB balloon floor are a reasonable starting point for a lightly used
Gogs/SQLite and Samba server; reserve additional memory for its host. A small
high-priority zram area absorbs short pressure spikes; the lower-priority
SSD-root swap file provides an emergency backstop. Omit `--balloon-min` for a
fixed 2 GiB allocation.

The per-device SSD, discard, and backup flags are deliberately explicit, so a
rerun reconciles an existing VM to the intended policy. Discard is useful when
the Proxmox storage stack can reclaim freed blocks even though the underlying
medium is rotational. The backup flags include all four disks in Proxmox VM
backups, but do not create a backup job or make a live SQLite snapshot
application-consistent. If cluster data is independently replicated and
rebuildable, `--no-disk-backup cluster-data` can avoid duplicating it in every
VM backup. Keep `git-data` backed up as one coordinated Gogs recovery set.

No SSD cache is allocated in this low-traffic example: a cache would
consume shared SSD capacity and add recovery complexity without
a demonstrated need. Samba's small disposable TDB metadata cache stays at
`/var/cache/samba` on the root SSD. `--samba-metadata-cache PATH` can place it
on another already mounted SSD filesystem, but it is not a file-data cache and
must not point inside a share or the Gogs data tree. Gogs already supplies the
server side of Git LFS; `--git-lfs` installs the client and therefore is not
needed on this server command.

Basaltwater identifies all data devices by stable serial, requires new devices
to be blank, and mounts the ext4 filesystems before Gogs or Samba creates data.
Gogs and each Samba share then check the mount marker. A missing or wrong mount
stops setup instead of allowing repositories, LFS objects, or shared files to
spill onto the SSD boot filesystem.

The Gogs service requires the mount containing its data configuration before
starting. Samba likewise installs dependencies for its managed share paths and
custom metadata cache. These dependencies apply on subsequent boots, including
when a data mount uses fstab's `nofail`; retain the persistent mount definitions.

This automation initializes blank disks allocated with a new VM and reconciles
the declared Proxmox hardware flags on managed disks during reruns. It does not
adopt an unrelated existing disk, migrate populated Gogs data, or put live
Gogs data on CIFS/Samba. Samba is appropriate for a consistent offline archive
or export, not as the live SQLite, repository, or LFS-object filesystem.

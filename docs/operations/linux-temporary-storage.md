# Linux temporary storage

`/tmp` can be a size-limited tmpfs. Use it for small, bounded scratch files
that the creating operation removes on exit. In shell procedures, use
`mktemp` with an exit trap. In Python, use a scoped temporary directory or
file. Keep runtime sockets and locks in their existing runtime directories.

Use a verified disk-backed location for large downloads, archive extraction,
test databases, browser profiles and build intermediates, even when the job
deletes them at completion. Basaltwater setup defaults to `/var/tmp` when
`TMPDIR` is unset. Check the mount and available blocks and inodes before a
large job. An explicit `TMPDIR` or a local mount policy can change where the
bytes land.

```sh
findmnt -T /tmp
findmnt -T /var/tmp
findmnt -T "$HOME"
df -h /tmp /var/tmp "$HOME"
df -i /tmp /var/tmp "$HOME"
```

Remote CachyOS setup uploads, recall source staging and rootless browser test
instances use private directories in `/var/tmp` and clean them up when they
finish. If a hard kill leaves one behind, use the reported stage path or test
instance name to identify the directory. Confirm setup or reconstruction has
stopped, or that the test container and network have been removed, before
removing the directory.

Managed terminal-agent installs and updates set their child processes'
`TMPDIR` to `/var/tmp` for vendor download and extraction scratch.

On Linux, `make artifact-check` uses a private `basaltw-wheel-*` directory
under `/var/tmp` by default or under an explicit `TMPDIR`. The source copy,
wheel, build and installation scratch, logs and test environment are scoped
to that directory and removed on exit. If interrupted by a hard kill,
confirm the build and its children have stopped before removing leftovers.

The installed-browser filtering check removes its disposable profile when it
exits. It creates native profiles under `/var/tmp` and Flatpak profiles under
the browser's cache. After a hard kill, confirm that the browser using the
`basaltwater-blocking-profile-*` directory has stopped before removing it.

Basaltwater's managed Playwright launchers and Linux `basaltw agent browser`
commands default browser profiles and download scratch to `/var/tmp`. They
honor a nonempty `TMPDIR` in the browser process's environment. Existing
managed launchers pick up the change when saved setup reconciles them.

Store artifacts returned to another command, worker, or reviewer under the
owning account's private state or in an explicit private output directory.
Use cache directories for reproducible downloads and build data. Keep
evidence outside Git. For Linux desktop QA, use the returned paths under
`~/.local/state/basaltwater/desktop-artifacts`, the existing recorder state
directory and the private screenshot directory. [Desktop evidence output](../workstations/native-qa-evidence.md#choose-an-evidence-output-directory)

On Linux, the project development skill retains command logs and CSS-sized
screenshot derivatives under `~/.local/state/basaltwater/development-artifacts`.

Use `basaltw agent storage inspect --summary --json` to review current usage
and `--path ABSOLUTE_DIRECTORY` for an exact root. Before clearing retained
output, check that the producer has finished and that no run ledger, recorder,
report or active handoff still references the files. Remove only reviewed
bundles the workflow no longer needs. Keep prior artifact paths usable
through review. The system maintenance job handles its own recognized stale
staging patterns in `/tmp` and `/var/tmp`. [Storage inventory](../agents/storage-cleanup-evidence.md#gather-evidence) · [Maintenance cleanup](maintenance-state.md#cleanup-and-state-safety)

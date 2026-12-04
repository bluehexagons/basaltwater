# Basaltwater v2.0 preview and release qualification

The current preview candidate is `v2.0.0-rc.6` (Python package `2.0.0rc6`).
The latest final release remains `v0.2.0`. This document is the qualification
record and release gate for the eventual stable `v2.0.0` release.

The `v2.0.0-rc.1` tag remains available for audit. Its Python 3.11 and 3.15
checks failed before release publication. The next candidate corrected those
test failures and restored package version reporting in Git-based installs.

The [coverage map](plans/testing-coverage.md) records selected workflow checks,
including combined build/CI host setup and the later selected-builder
rollout. The exact-candidate matrix below governs release qualification.
The [roadmap](plans/roadmap.md) tracks remaining implementation work.

## Version and publication model

| Stage | Git tag | Python package version | Installer behavior |
| --- | --- | --- | --- |
| Development | `main` | Current preview version | Selected by `dev` |
| Preview candidate | `v2.0.0-rc.N` | `2.0.0rcN` | Opt in by selecting the exact tag; GitHub release is marked prerelease |
| Stable release | `v2.0.0` | `2.0.0` | Selected by `stable` after final qualification |

Increment `N` for each new candidate. Do not move or reuse a published tag.
The release workflow marks `-rc.` tags as prereleases, and the installer’s
`stable` channel matches only unqualified `vMAJOR.MINOR.PATCH` tags. Preview
users select an exact candidate, for example `basaltw channel
v2.0.0-rc.6`. A release candidate is for qualification and feedback; it does
not claim that the stable release matrix has passed.

Publishing a preview requires the tag’s Python package version to match the
candidate number and the release CI checks to pass. The package metadata check
compares the version against the exact tag on release builds, including the
final stable tag. After a failed candidate, fix the issue, increment the
candidate number, and record which previously passed cases need to be repeated.

Basaltwater replaces the repository and runtime namespace. The distribution is
`basaltwater`, the Python entry point is `basaltwater.py`, and the command is
`basaltw`. Internal callers, install/staging paths, state directories, services,
accounts, locks, skills, generated configuration, and deployment manifests use
the new namespace. The gateway command is `basaltwater-web`. New disk serials
and cache volume groups use Basaltwater names; existing storage retains its
durable identities as described in the current
[Proxmox storage guide](operations/proxmox.md).

The infra-tools cutover is complete for the managed fleet. Its migration engine
and automatic client/target migrations are retired. Any remaining old
installation or interrupted cutover requires the pinned
[intermediate version](migration-guide.md) before current setup.
There are no persistent old-name aliases, environment fallbacks, or historical
release support after cutover. The repository is hosted at
`bluehexagons/basaltwater`.

## Repository verification

- The default suite exercises the renamed callers, setup plans, service
  configuration, authentication, agent integrations and state handling.
- Retirement fixtures verify that old installations and incomplete journals
  stop setup without mutations, while current runtime activation preserves
  Syncthing traversal and respects unfinished systemd recovery.
- Installer tests cover new root/user installations, Debian/CachyOS selection,
  custom destinations, source activation failure and interruption recovery.
- The fresh wheel is built, installed and exercised outside the source tree.
  Packaging rejects retired entry modules and skill IDs.
- `make check` validates CLI docs, metadata, generated brand assets and tests.
  Visual identity and contrast checks remain described in [BRANDING.md](brand/README.md).

## Qualification protocol

Run live cases only on disposable systems and data. Mocked system calls,
fixtures, static panel specimens, and development-host observations do not
qualify a release candidate. Test the exact candidate commit and retain a
short, reviewed result for every required case. Never commit credentials,
private hostnames, personal data, or raw logs that contain them.

### Prepublication verification

After preparing the candidate's package version, run the **Release** workflow
manually on the branch containing the candidate. Enter the intended Git tag in
`release_tag`. The following command targets the final `2.0.0` package on `main`.

```bash
gh workflow run release.yml --ref main -f release_tag=v2.0.0
```

Confirm the workflow's `headSha` matches the full commit under qualification.
The manual run validates the planned tag, runs the Debian release checks on
Python 3.11 and 3.15, and uploads an installation-tested wheel for review. The
tag and GitHub release remain unpublished.

Use `commit-<full-sha>` to exercise the candidate on disposable hosts before
the tag exists. Exercise planned-tag resolution using a Git fixture. Complete
the [stable matrix](release-stable-matrix.md) before pushing the final tag.
The tag push reruns the checks and publishes the wheel from that run. Perform
the public installer and download checks once the tag is visible.

### Preview publication gate

- [x] `pyproject.toml` declares `2.0.0rc6` for `v2.0.0-rc.6`.
- [x] Release CI passes on Python 3.11 and 3.15, builds the wheel, and
  installs and smoke-tests the packaged launchers on Python 3.13.
- [x] The GitHub release is marked **pre-release** and contains the wheel built
  from the tagged commit.
- [x] An isolated disposable controller installs the exact candidate tag and
  reports its candidate version through `basaltw --version` and
  `basaltw channel`.
- [x] `stable` still selects the latest unqualified stable tag; preview tags
  remain opt-in.

Passing this gate permits a preview for feedback. It does not pass the live
qualification matrix or authorize the final stable release.

### Development verification after RC 6

Disposable Debian 13 guests and controller accounts exercised development
commit `12e83e63551df6045205517250354024fc58a30f` on 2026-12-04 UTC. Its
package reports `2.0.0rc6`. The stable matrix still requires the exact commit
intended for `v2.0.0`.

| Cases | Observations |
| --- | --- |
| REL-01, REL-02, INS-02 | The wheel installed outside the checkout. A controller installed RC 6, updated to the pinned development revision, followed `dev`, and returned to the pinned revision. A refused switch to `stable` left the installed revision intact. The private file and synthetic credential retained their bytes, ownership, and modes. |
| INS-01, USR-01 | Fresh `agent_vm` and `server_web` VMs and an unprivileged `server_web` LXC passed setup and reboot. Rename refused while the panel and approval units referenced the old login. A configuration without those references preserved the numeric IDs, private file, Nginx, storage timer, and SSH access under the new login through reboot. |
| INS-02, INS-03 | A killed setup process left the package-reconciliation operation marker. A normal rerun refused runtime activation. The saved setup and machine state, both mount identities, service state, Syncthing certificate, and fixture file contents and modes matched the baseline before the interrupted operation was archived. A saved-config deployment to development commit `6239b705340e450160b0fca7e6b4a91330e2aace` completed. The mounts, data, and services passed again after reboot. |
| PRV-01 | The standalone HTTPS approval portal rejected anonymous access, a forged origin, and a replay. It ran the exact reviewed command once and recorded success. The resulting fixture had the expected root ownership and mode. |
| T3-01 | The managed T3 Code 0.1.13 service started on a fresh VM, served private HTTPS pairing, granted the expected permissions, and rejected reuse of the pairing code. The service returned after reboot. The owner and V2 state databases passed integrity checks with the service stopped. The service then restarted successfully. |
| BRW-01 | Native Debian Firefox 153.8.0 ESR rejected the managed gateway in a clean profile and reached it after the SSH-verified CA was enrolled in a disposable profile. The tagged candidate needs the full interactive ESR checklist. |
| SEC-01, SEC-02, TLS-01 | The web VM passed audit-event and missing-source checks. Missing tools, stopped `auditd`, and a missing rule preserved cursors. Audit, Fail2ban, and SSH retention gaps remained visible after a healthy run. The certificate CLI correctly distinguished a configured CA, public trust, missing or unconfigured trust, and hostname mismatch. |
| STO-01, STO-02, STO-03 | A clean Proxmox NAS mounted its cached data and separate backup disks, verified writethrough mode, and started Samba, Gogs, and Syncthing. An authenticated SMB3 client wrote and read a fixture. A failed data mount prevented all three services from starting. They recovered when the mount returned, preserving the filesystem IDs, file bytes and modes, and Syncthing device certificate. A missing backup mount blocked the mirror. After a parity check found damage, another mirror run preserved the healthy backup. The documented restore recovered the original bytes, ownership, and mode and passed verification. |

The browser harness fixes in `6239b705340e450160b0fca7e6b4a91330e2aace`
passed all 100 Chromium and Firefox cases with the required Guacamole fixture.
The repository checks ran 10,951 tests with 25 skips and verified the installed
wheel outside the source checkout.

The remaining candidate checks include representative target upgrades,
interrupted setup and recovery, the complete privileged refresh lifecycle,
authenticated T3 client/provider and Connect workflows, native Firefox ESR and
supported XRDP clients, storage fault and restore cases, signed build delivery
and rollback, and prepublication sign-off. The
[stable matrix](release-stable-matrix.md) defines the evidence for each case.

## Choose a topic

<a id="candidate-results"></a>
<a id="v200-rc6"></a>
- [Current preview candidate evidence](release-candidate-current.md) Qualification recorded for v2.0.0-rc.6.

<a id="v200-rc5"></a>
<a id="v200-rc4"></a>
<a id="v200-rc3"></a>
<a id="v200-rc2"></a>
- [Earlier preview qualification](release-candidate-history.md) Dated evidence for rc.5 through rc.2.

<a id="stable-qualification-matrix"></a>
<a id="result-record-and-prepublication-sign-off"></a>
<a id="post-publication-verification"></a>
- [Stable qualification matrix](release-stable-matrix.md) Exact-candidate gates, sign-off, and post-publication checks.

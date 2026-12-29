# Basaltwater v2.0 release qualification

The final transitional preview is [`v2.0.0-rc.7`](release-candidate-current.md)
(`2.0.0rc7`). The latest final tag is `v0.2.0`. The
[stable qualification matrix](release-stable-matrix.md) defines what the exact
`v2.0.0` commit must pass. Track stable work in [issue #104](https://github.com/bluehexagons/basaltwater/issues/104).

| Stage | Git tag or branch | Package version | Installer selection |
| --- | --- | --- | --- |
| Development | `main` | Current preview | `dev` |
| Preview | `v2.0.0-rc.N` | `2.0.0rcN` | Exact tag, for example `basaltw channel v2.0.0-rc.7` |
| Stable | `v2.0.0` | `2.0.0` | `stable`, which selects the latest final tag |

Increment the candidate number for each published attempt. Keep published tags
immutable. Match the tag to package metadata, require release CI and an isolated
launcher smoke test, and mark preview releases as prereleases.

The supported upgrade baseline is a recent Basaltwater installation. For an old
infra-tools installation or an interrupted namespace cutover, use the pinned
intermediate version in the [migration guide](migration-guide.md).

## Repository verification

Run the [contributor checks](agents/contributing/README.md#standard-checks).
The release workflow exercises supported Python versions on Debian, verifies
package and CLI metadata and installs the wheel outside the source tree.

## Qualification protocol

Run live cases on disposable systems and data. Record the exact commit, profile,
environment, outcome and evidence for each required case. Keep raw logs and
identifying details in private records. Development checks and results from
earlier tags help select cases to repeat. Only results from the intended stable
commit satisfy the final matrix.

### Prepublication verification

Set package metadata to the intended version. Run the **Release** workflow
manually with the intended tag and the branch containing the candidate:

```bash
gh workflow run release.yml --ref main -f release_tag=v2.0.0
```

Confirm the run's `headSha` matches the candidate. Use its installation-tested
wheel for review. Qualify disposable hosts with `commit-<full-sha>`, exercise
planned-tag selection in a Git fixture and complete the stable matrix before
pushing the tag. The tag workflow reruns checks and signs the wheel,
`install.sh`, `install.ps1` and `SHA256SUMS`. Verify public installer selection
and download URLs afterward. In a clean directory, download all four release
assets. Follow the [release verification procedure](getting-started/installation-paths.md#verify-a-release-installer)
for each file, then run `sha256sum --strict --check SHA256SUMS`. Confirm that
changing a byte in a disposable copy fails verification before executing it.

<a id="candidate-results"></a>
<a id="v200-rc6"></a>

- [Transitional preview and candidate evidence](release-candidate-current.md) describes RC 7 and records prior results.

<a id="stable-qualification-matrix"></a>
<a id="result-record-and-prepublication-sign-off"></a>
<a id="post-publication-verification"></a>

- [Stable qualification matrix](release-stable-matrix.md) defines exact-commit cases, sign-off and postpublication checks.

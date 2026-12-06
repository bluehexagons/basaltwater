# Check rendering and compare captures

## Choose a topic

<a id="run-a-project-check"></a>
<a id="gate-captures-on-runtime-and-build-evidence"></a>
<a id="capture-two-revisions"></a>

- [Capture images for a visual comparison](visual-comparison-capture.md) Use project checks, verify runtime and build evidence, and capture two revisions.

<a id="compare-existing-captures"></a>
<a id="compare-linear-hdr-pfm-captures"></a>
<a id="review-a-batch"></a>
<a id="import-existing-captures-with-sidecars"></a>
<a id="review-transition-sequences"></a>
<a id="compare-two-saved-recipe-runs"></a>
<a id="export-a-contact-sheet"></a>
<a id="export-and-inspect-the-consumer"></a>

- [Compare and review visual captures](visual-comparison-review.md) Compare LDR and HDR captures, import PNGs with sidecars, pair saved recipe runs, and export contact sheets.

## Compare named recipe cases

When a recipe saves one PNG with a JSON sidecar per named case, compare two
[case checkpoints](visual-comparison-capture.md#retain-case-results-and-captures)
directly. Use the version 1
[sidecar mapping](visual-comparison-review.md#import-existing-captures-with-sidecars)
from the project to select the observed settings to compare.

```bash
basaltw agent visuals compare-cases before/basaltwater-case-checkpoint.json \
  after/basaltwater-case-checkpoint.json --mapping sidecars.json --output review --json
```

By default, both checkpoints must be complete, contain the same IDs, and
have no reported renderer error.
Gallery order follows the before checkpoint. Repeat `--case CASE_ID` to
compare only selected cases in the given order, including passed cases in a
partial run. Only the selected cases need their image files and sidecars.
Each selected case must have passed and reference exactly one PNG in each run.
Keep the entire evidence directory with its checkpoint, images, and sidecars.
The command records review image hashes and checks mapped observations before
creating the gallery. Use `--allow-incompatible` for side-by-side inspection
when corresponding captures use different settings.

Pass `--layout layout.json` to add labels or High/Low links. The version 1
layout accepts up to 128 entries keyed by the case `id`. Each entry can have
`label`, `group`, `variant`, `baseline_pair`, and `quality_keys`. List any
quality keys among the sidecar mapping's `compare_keys`.

```json
{
  "version": 1,
  "pairs": [
    {"id": "deck", "variant": "High"},
    {"id": "deck-low", "variant": "Low", "baseline_pair": "deck", "quality_keys": ["modelQuality"]}
  ]
}
```

Quality grids require both the variant and its baseline in the comparison.
A variant selected on its own keeps its label and renders as a single pair.
Use `import-captures` if you need to specify shared crops.

## Capture and review named cases across revisions

Use `--case-review` with [`check-revisions`](visual-comparison-capture.md#capture-two-revisions)
to run both pinned checkouts with one settings snapshot and build the gallery
as part of the check.

```bash
basaltw agent visuals check-revisions stage-shots --repository . \
  --before BASE_REVISION --after CANDIDATE_REVISION --settings shots.json \
  --case-review captures/case-review.json --output stage-revision-review --json
```

Both recipes write the declaration at that relative path under their own
evidence directories. Its version 1 format supplies the sidecar `mapping`
and, optionally, the case `layout`. Keep the declared files under the
evidence directory and specify their paths relative to the declaration.

```json
{"version": 1, "mapping": "review-mapping.json", "layout": "review-layout.json"}
```

The recipes must complete the same set of passed cases and retain one PNG
and its sidecar per case. The mapping and layout rules must match across
revisions. Mismatched rules or capture observations leave the check incomplete
and retain both runs for diagnosis. On success, `comparison.json` includes
`review.viewer`, `review.batch_report`, and `review.review_manifest`.
Use the batch report with `contact-sheet --quality-grid` when the layout
links quality variants.

To queue the same comparison in the active CachyOS KDE session, use
`basaltw desktop --native develop compare` with `--project` instead of
`--repository`. Omit `--output` so the task owns the private evidence directory.
After the task finishes, read `comparison_report` from its status and open the
`review.viewer` path in that report. The supervised Debian desktop supports the
same option once its running supervisor has been refreshed.

# Compare and review visual captures

[Topic index](visual-comparisons.md)

## Compare existing captures

`basaltw agent visuals compare` turns two PNG captures into a standalone HTML
viewer with synchronized scrolling and zoom, an adjustable overlay, amplified
pixel differences, changed-pixel counts, and capture settings beside each image.
It uses the existing capture tools; no graphics application or browser is
installed by this command.

```bash
basaltw agent visuals compare before.png after.png \
  --before-settings before.json --after-settings after.json --json
```

Open the returned `viewer` file in a browser. Images and metadata are embedded;
the viewer needs no server, external scripts, or network access. Follow the
[browser session policy](../agents/browser-automation.md#choosing-playwright-or-collaborative-preview)
when automating it, or open it on the managed native desktop when that is the
requested surface. A viewer intended for the T3 client needs an explicitly
requested managed publication because its browser cannot read VM-local files.

PNG comparisons and batch galleries default to **T3 compact**, with
neutral dark panels, smaller controls and metadata collapsed below each image.
Expand **Before metadata** or **After metadata** to inspect the full records;
choose **Roomy** in Layout for larger spacing. Compatibility warnings and manual
inspection controls remain visible. Layout changes affect presentation only;
they do not change the embedded evidence or verification results.

Output defaults to a new private directory under
`~/.local/state/basaltwater/visuals/`. `--output DIRECTORY` chooses a new artifact
directory and refuses existing paths. PNGs are read without following their
final symlink, with limits of 16 MiB, 16 megapixels, and 16384 pixels per side.
Metadata JSON must be a regular file no larger than 64 KiB and contain an object
with finite numeric values.
The original images and settings remain unchanged. `comparison.json` records
their paths, dimensions and SHA-256 hashes alongside the supplied settings.

Overlay and difference require equal dimensions; mismatches remain visible
side by side and disable those modes rather than rescaling the images.
Differences use browser-decoded RGBA pixels, including alpha changes. Counts
are observations, not automatic pass/fail thresholds. Record scene, camera,
seed, simulation tick/frame, resolution, renderer, device and application
version when those affect the comparison. Different rendering backends or
timing can produce differences without a regression.

Matching requested settings or PNG hashes alone do not establish a controlled
comparison. Check the actual frame, applied graphics settings, backend/device
and complete image content. If a project batch manifest is incomplete, preserve
the strict comparison's refusal. Original per-image runtime records can support
a separate settings check followed by pixel comparison; record that method and
its limits explicitly. Do not invent missing metadata or report the refused
strict check as passed. If runtime observations are missing, repair the project
harness and recapture. Keep randomized scenes or unsettled presentation out of
whole-image equality claims unless the fixture controls them.

### Compare linear HDR PFM captures

Use two `.pfm` files for linear HDR comparisons:

```bash
basaltw agent visuals compare before.pfm after.pfm \
  --exposure -2 --relative-floor 0.000001 --json
```

The PFM reader supports RGB `PF` and grayscale `Pf`, little- and big-endian
float32 samples, bottom-to-top rows, comments in the header and a finite,
nonzero scale. The scale's sign selects byte order; its magnitude multiplies
samples. Negative and HDR values are retained. NaN, Infinity, scale overflow,
truncated payloads and trailing payload bytes fail before output creation.
Inputs must be regular files with no final symlink. Each file is bounded to
16 MiB, 16 megapixels and 16384 pixels per side; the header is limited to
4096 bytes. The byte limit also bounds decoded sample storage.

`comparison.json` records hashes, dimensions, channels, scale, sample range,
finite-value checks and linear error metrics: mean/max absolute error, root
mean square error, mean/max relative error and changed sample count. Metrics
include every channel, using **before** as the reference. Relative error is
`abs(after - before) / max(abs(before), relative_floor)`; `--relative-floor`
must be finite and positive and controls behavior near zero. It is a numerical
denominator floor, not a rendering acceptance threshold. Unrepresentable
metrics fail explicitly. Equal dimensions and channel counts are required for
metrics, overlays and differences; mismatches retain side-by-side viewing and
record unavailable metrics. PNG/PFM mixed pairs are refused.

The standalone PFM viewer provides synchronized scroll, zoom, a 50% linear
overlay, absolute linear differences and exposure from -32 through 32 stops.
`--exposure` sets its initial exposure. Display multiplies linear values by
`2^exposure`, clamps to `[0, 1]`, then encodes sRGB; negative values display
black and bright values clip. Exposure changes presentation only. Metrics
always use the original scaled linear samples. The tool assumes the project
provided linear samples in matching color spaces; PFM has no color profile.

No error metric selects pass/fail. Projects own rendering tolerances, fixture
interpretation and acceptance. A
successful command means comparison evidence was generated. Batch galleries
and managed revision capture continue to accept PNGs; project recipes can
produce PFM pairs and invoke `visuals compare` separately.

## Review a batch

`basaltw agent visuals batch review.json --json` builds one portable gallery
for project-owned stages, cameras and quality levels. Image paths are relative
to the manifest. Each pair supplies actual observed settings; `compare_keys`
selects top-level values that must exist, be non-null and match in value and
type. Use nested objects for camera and renderer observations when appropriate.
Revision and stage labels can differ without making the cameras incompatible.

```json
{
  "version": 1,
  "title": "Prop revision review",
  "compare_keys": ["camera", "quality", "renderer"],
  "pairs": [{
    "id": "rear-high",
    "category": "silhouette",
    "before": {
      "image": "before/rear.png",
      "settings": {"camera": "rear", "quality": "high", "renderer": "project-renderer"}
    },
    "after": {
      "image": "after/rear.png",
      "settings": {"camera": "rear", "quality": "high", "renderer": "project-renderer"}
    },
    "crops": [{"name": "attachment junction", "rect": [120, 80, 160, 120]}]
  }]
}
```

The project owns its stage/camera recipes and the accuracy of observations.
Missing or different comparison settings and image dimensions refuse the batch
before output creation. `--allow-incompatible` explicitly retains these pairs
for side-by-side inspection with a warning, disabling overlay and differences.
It does not establish a controlled comparison or repair missing evidence.
The error names the pair and reports both values. For nested observations it
identifies the first differing field or array index within each comparison key,
such as `graphics/textures/resolution (before 1024, after 256)`.

The gallery reuses synchronized zoom/scroll, overlays and pixel differences.
Named crops frame a shared `[x, y, width, height]` rectangle in capture pixels
that fits both captures. **Copy link to this crop** includes the pair and crop
in the address fragment. Recipients need access to the same gallery URL or
file path. The link contains no notes.

Use **Download inspection record** to save manual inspection timestamps, notes,
the active pair and crop, zoom and scroll position, and comparison mode and
controls. Use **Open inspection record** to resume after closing the tab or
to carry notes to a regenerated gallery. The viewer matches exact pair IDs
and crop names. A changed image
hash or crop rectangle keeps the note visible and clears its inspected status.
A quality comparison also checks its linked baseline. Older records without
crop coordinates require a fresh look at named crops when the batch identity
differs. Notes for removed views appear under
**Notes for views no longer in this gallery**. Review records are private
evidence and remain separate files.

The viewer reports absent categories. For an asset review, the defaults are
`silhouette`, `underside`, `junction`, and `detail`. Include front/rear
silhouettes, undersides, attachment junctions and close-ups at useful scales.
For other surfaces, add a top-level `expected_categories` array of up to 32
unique labels, such as `["gameplay", "pause", "settings"]`. Use an empty array
when the review needs no category check. Category presence is coverage
metadata. Inspect each capture for the relevant defects.

Batches accept 1–256 pairs, up to 32 named crops per pair, a 1 MiB manifest,
and at most 128 MiB of embedded image data. Identical PNG bytes count once,
so multiple variants can share a baseline. Split larger runs. PNG limits and
private output rules match individual comparisons. `batch.json` records
observations, hashes, crops, compatibility issues and missing categories;
`index.html` embeds the images without external resources.

### Review controlled variants

Use the same project label in each pair's `group` field to group related
views in the selector. Use `variant` to label the after capture, for example
`"variant": "High contrast"`. For a baseline and several variants, declare one
pair per variant and point each before capture at the baseline.

Move any reused crop definitions to a top-level `shared_crops` list with
the same `name` and `rect` fields. Add `"crop_refs": ["attachment junction"]`
to each pair that uses that crop. Each reference must fit both images. Moving
between pairs in the same group keeps a selected shared crop when both pairs
reference it. Notes and inspection timestamps remain specific to each pair.

For a one-setting-at-a-time comparison, put the invariant observations in
`compare_keys` and add a pair-level `"vary_keys": ["contrast"]`. The setting
must be observed on both sides, be non-null and differ in value or type.
The two key lists must be disjoint. Missing observations and unchanged planned
settings follow the same strict refusal and side-by-side override as mismatched
invariants. Equal-size captures with matching invariants and the expected
change retain overlays and differences. Both key lists accept up to 32 keys.
Use `vary_keys` for project observations. The viewer derives image dimensions,
paths and hashes from the captures.

Expand **Observed setting changes** to see before and after values, missing
observations and planned changes. This includes differences in settings outside
the key lists. Add any setting that must remain fixed to `compare_keys`.
`batch.json` and the downloaded inspection record retain the change list and
variant labels. The `before_json` and `after_json` strings preserve values such
as `1.0` or large integer IDs through browser serialization.

### Import existing captures with sidecars

Use `visuals import-captures` when you already have before and after PNGs and
JSON sidecars. Keep the mapping with the project and write a pairing plan for
each pass. No declared recipe or new capture is required.

`mapping.json` maps up to 64 named observations to JSON Pointers. For
example, `/result/frame` selects `frame` inside `result`, and a pointer
can use a zero-based index to select an array item.
Choose the mapped keys to compare strictly. Map applied graphics values and
stable renderer identity fields. Renderer timings and counters can vary
between otherwise compatible captures.

```json
{
  "version": 1,
  "sidecar_suffix": ".capture.json",
  "settings": {
    "frame": "/result/frame",
    "graphics": "/result/graphics",
    "renderer": "/result/renderer/device",
    "modelQuality": "/result/graphics/modelQuality"
  },
  "compare_keys": ["frame", "graphics", "renderer", "modelQuality"]
}
```

Use `image` in `pairs.json` for a filename shared by both revisions. For
different filenames, give `before` and `after` as image paths or as objects
with `image` and an explicit `sidecar` path. Each path is relative to its side's
directory, and the side directories are relative to the plan file. Omitted
side directories default to the plan's directory. Absolute paths also work.
By default, `view.png` uses `view.png.capture.json`. Each mapped pointer must
exist in each sidecar.

```json
{
  "version": 1,
  "before_dir": "before",
  "after_dir": "after",
  "expected_categories": [],
  "shared_crops": [{"name": "Trim seam", "rect": [120, 80, 540, 240]}],
  "pairs": [
    {"id": "max", "image": "max.png", "variant": "Max", "crop_refs": ["Trim seam"]},
    {
      "id": "low", "image": "low.png", "variant": "Low", "crop_refs": ["Trim seam"],
      "baseline_pair": "max", "quality_keys": ["modelQuality"]
    }
  ]
}
```

The plan accepts the batch's labels, groups, crops, sequence and `vary_keys`.
`baseline_pair` links a quality variant to another pair in the same plan or
batch. Both rows compare the same quality level across revisions. Each named
crop on the variant must use the same name and rectangle on the baseline.
Optional `quality_keys` select compared observations to display on the grid.

```bash
basaltw agent visuals import-captures pairs.json --mapping mapping.json --output review --json
```

The result's `review_manifest` is a standard batch manifest with absolute
paths to the source PNGs and their SHA-256 hashes. Pass it to `visuals batch`
to rebuild the gallery, or open `viewer` and pass `batch_report` to
`contact-sheet`. Import uses the same strict compatibility checks as a
regular batch. It retains evidence
with incompatible observations only when `--allow-incompatible` is given.
The mapping is bounded to 64 KiB. The plan, each sidecar and the expanded
manifest are each bounded to 1 MiB.

Any batch capture can declare an optional lowercase `sha256` digest. A
changed PNG is refused before output creation, including with
`--allow-incompatible`. Reimport with matching sidecars to review replacement
captures.

### Review transition sequences

Add `"sequence": {"fps": 12}` at the top level of a batch manifest and list
its pairs in chronological order. Each pair is one synchronized before/after
frame. For a batch with still views and a transition, set
`"sequence": {"fps": 12, "pair_ids": ["frame-001", "frame-002"]}`.
Supply unique IDs of existing pairs in playback order. All pairs remain
available in the View menu. Play starts from the first frame when the current
view is a still. Without `pair_ids`, playback uses every pair in manifest order.

Include the observed simulation frame/time in each side's settings and in
`compare_keys`, alongside camera and renderer observations. The project owns
pairing, equal capture steps and deterministic transition preparation.

The gallery adds a keyboard-accessible frame scrubber and Play/Pause control.
Playback advances both images together, retains zoom and scroll, and stops
at the last frame or a decode error. It also retains the comparison mode when
the pair supports it. Incompatible pairs disable overlays and differences.
Scrubbing, changing views, entering notes or hiding the tab pauses playback.
Playing through a frame never marks it inspected. Notes and inspection records
remain per frame and crop. Download the record to retain them.

`fps` accepts a finite number greater than zero through 60. Cadence and the
explicit playback order are included in the batch identity and downloaded
record. The browser waits for both images before advancing. Decoding and
pixel-difference computation can slow playback. Measure display cadence
with the project's timing harness. Split longer transitions to stay within
the batch limits of 256 pairs and 128 MiB of embedded image data.

## Compare two saved recipe runs

Run the same `visuals check` recipe twice with `--review-manifest` and retain
each evidence directory. Pass their `check.json` files to the comparison:

```bash
basaltw agent visuals compare-runs before/check.json after/check.json \
  --output run-comparison --json
```

The command reads each successful check report and its linked `batch.json`.
It matches exact pair IDs, comparing the two runs' baseline captures and the
two runs' variant captures. The variant comparison keeps the recipe's pair
ID. The baseline comparison usually adds `/baseline`. Repeated baselines with
identical observations and crop definitions can share one row. Named crops
carry over, and a name used by both runs must have the same rectangle.
By default the two runs must contain the same pair IDs. Repeat `--pair ID`
to compare a subset of pairs present in both runs or split a large gallery.

The source galleries must have passed their checks and declare matching keys.
Across runs, the recipe's `compare_keys` and the pair's `vary_keys` must now
match in both value and type. This compares, for example, the observed low
texture setting in one run with the observed low texture setting in the other.
The command preserves observed values and checks the original PNG hashes and
actual dimensions. `--allow-incompatible` permits cross-run setting or size
differences for side-by-side review. The report retains the issues, and those
pairs have no overlay or pixel difference mode.

On a variant comparison, choose **Quality grid** to see before and after as
columns, with the baseline above the variant. The headings show the observed
values of the recipe's varied settings. All four captures share the chosen
crop, zoom and scroll position. Review notes and inspection status apply to
the active comparison. Select the baseline pair to mark its inspection.

Use the returned `viewer` for the full gallery and pass `batch_report` to
`contact-sheet`. The input reports are version 1 JSON, bounded to 16 MiB per
file. A run directory can move together with its `check.json`, linked batch
report, and PNGs. Keep their relative layout. The comparison opens those
files under the supplied run directory and verifies the saved batch identity
and capture hashes. New batch identities also cover the comparison keys
and recorded run provenance. The combined gallery uses the same 256-pair
and embedded image limits as `visuals batch`.

## Export a contact sheet

Use the `batch_report` from a batch, recipe gallery, or run comparison.
`basaltw agent visuals contact-sheet GALLERY/index.html --list` reads the
adjacent `batch.json` and prints the exact IDs and crop names. You can also
pass that JSON file directly. Add `--json` for the `choices` array.
Install Pillow in the Python environment running `basaltw`, for example with
`python -m pip install '.[visuals]'` from a Basaltwater checkout in a virtual
environment.

```bash
basaltw agent visuals contact-sheet run-comparison/batch.json \
  --pair rear-high/baseline --crop rear-high 'attachment junction' \
  --output compact-review --json
```

Repeat `--pair ID` for full captures or `--crop ID NAME` for named crops, in the
desired order. Make 1–12 selections. The command verifies the batch identity and
the recorded SHA-256 of each selected still PNG at the path in the batch
report. It applies crops in source pixels and fits each tile within 360 × 200
pixels without enlarging it. Use `--tile-size WIDTH HEIGHT` for fine detail,
with 64–2048 pixels per side and a 32-megapixel limit for the finished sheet.
The `contact_sheet` result points to a standalone PNG with before and after
columns. Rows with compatibility issues are labeled.

Use `--quality-grid` with a variant pair that has a linked baseline, either
from `compare-runs` or from a batch with `baseline_pair`. It puts the baseline
above the variant and uses the requested crop for all four captures. The
`--list` output shows the available baseline links.

```bash
basaltw agent visuals contact-sheet review/index.html --quality-grid \
  --crop low 'Trim seam' --tile-size 960 540 --output seam-review --json
```

Generate these artifacts with Basaltwater's Linux CLI, including from WSL when
the retained paths are available there. The HTML and PNG outputs can be opened
on other platforms without Basaltwater or Blender.

## Measure capture repeatability

Use `visuals repeat` to capture the same recipe twice from separate managed
worktrees pinned to the same Git revision. Both runs receive the same settings
snapshot. Pass a batch manifest emitted by the recipe and install the Pillow
extra described above.

```bash
basaltw agent visuals repeat stage-materials --repository ~/repos/my-game \
  --revision HEAD --settings ~/capture-settings.json \
  --review-manifest captures/review.json --pair texture --json
```

Repeat `--pair ID` to select recipe pairs, or omit it to measure all pairs.
Repeatability compares each matching capture setting across the two runs.
The command checks the same observed settings, dimensions and image hashes
as `compare-runs` and retains both check reports and a gallery. A failed
capture or incompatible observation stops measurement and retains the reports.

The `repeatability_report` records counts and percentages of changed pixels
for the full view and each named crop. A pixel is changed when any decoded
8-bit RGBA channel differs. Maximum and mean deltas use each pixel's largest
absolute channel difference. These two runs measure one instance of variation
under the observed settings. Projects can use it to interpret a revision
comparison and choose their own acceptance thresholds.

## Export and inspect the consumer

Keep interchange recipes in the asset's project. Use the existing declared
`visuals check` recipe boundary to orchestrate this reusable sequence and retain
the result under `BASALTWATER_VISUAL_EVIDENCE`:

1. Save a working `.blend` checkpoint without replacing the source. Record its
   hash, frame and selected objects; inspect it with `agent blender inspect`.
2. Export into a new directory using the project's format, axes, scale,
   modifier, UV, material/baking and animation options. Record actual options
   and require exporter completion plus all companion files.
3. Copy the export and its companions to a relocated directory, then reimport
   into an empty scene. Force texture loading or render to expose missing
   references. Save the imported scene as another checkpoint and inspect it.
4. Compare evaluated bounds, triangle counts, normals, UVs and material-to-face
   assignments using the project's tolerances/mapping. Seams and triangulation
   can change vertex/object counts; equal counts do not prove equivalence.
5. Invoke the project-owned consumer capture recipe on the exported asset.
   Record the actual camera, renderer/device, quality and applied materials.
   Produce a batch manifest with silhouettes, undersides, junctions and details
   for before/after captures. Include both modeling diagnostics and consumer
   captures as appropriate, comparing each with compatible observations.
6. Write an asset lineage manifest referencing the source inspection report,
   every exported file to verify, and the matching runtime gallery pairs.
7. Inspect those views and crops, download the inspection record, and report
   geometry differences, appearance defects and unverified checks separately.

The recipe owns export/import APIs, object identity mapping and consumer
launch/camera semantics; Basaltwater does not infer these from a file extension
or a successful Blender render. A procedural Blender shader may require baking
or a consumer-specific material assignment. Use project-native commands for
manual execution too. Run the declared recipe deliberately, for example:

```bash
basaltw agent visuals check asset-roundtrip --repository ~/repos/my-game \
  --settings ~/asset-review-settings.json --timeout 600 \
  --review-manifest captures/review.json --asset-lineage lineage.json --json
```

Write `lineage.json` under `BASALTWATER_VISUAL_EVIDENCE`. The version 1
manifest accepts up to 64 assets and up to 64 export and capture references
per asset. For example:

```json
{
  "version": 1,
  "assets": [{
    "id": "prop",
    "inspection": "blender/report.json",
    "exports": [{
      "path": "exports/prop.glb",
      "sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
    }],
    "captures": [{"pair": "rear-high", "side": "after"}]
  }]
}
```

The recipe records the actual SHA-256 after export. Export paths default to
the evidence directory. An export with `"root": "repository"` uses a
repository-relative path. The successful Blender inspection must name a
`.blend` checkpoint inside either directory. Runtime references name exact
pair IDs and sides from that recipe's gallery. The manifest is bounded to
1 MiB, and hashed checkpoints and exports are bounded to 512 MiB per file
and 2 GiB total.

`check.json` links the gallery and the verified `asset_lineage_report`.
Together they retain checkpoint and export hashes, Blender scene, view layer
and frame, and the runtime image hashes and observed settings. Basaltwater
checks the bytes. The project recipe establishes which exporter options it
used, which exports the runtime loaded, and whether interchange checks passed.
Fail the recipe for missing imports/captures or
unapplied settings. Keep intentional intersections configurable in project
settings and pass designated pairs to Blender inspection as described in the
[Blender reference](../../common/agent_skills/basaltwater-cachyos-desktop/references/blender.md).

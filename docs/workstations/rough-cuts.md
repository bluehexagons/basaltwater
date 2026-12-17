# Frame-based rough cuts for Kdenlive

Use trusted local footage on Linux with FFmpeg and ffprobe. For verification and
preview rendering use Kdenlive with `--verify-file` and `--render` (tested with
26.12.0). The CachyOS selections are `--av-tools` and `--kdenlive`. No Python
editor bindings are required. Run as the workstation user. This invokes the
editor and probes files directly, outside the [bounded analyzer](media-analysis.md).

Save a UTF-8 JSON object as `edit.json` beside the media. For example, this cut
uses two one-second video excerpts with a continuous two-second soundtrack.

```json
{
  "version": 1, "height": 720, "fps": 60,
  "tracks": [
    {"name": "Picture", "kind": "video", "clips": [
      {"source": "wide.mp4", "in": 30, "frames": 60},
      {"source": "close.mp4", "frames": 60, "blur": 8}
    ]},
    {"name": "Titles", "kind": "video", "clips": [
      {"at": 60, "frames": 60, "title": {"text": "Round two", "size": 48, "x": 60, "y": 560, "bold": true, "color": "#ffeebb"}}
    ]},
    {"name": "Music", "kind": "audio", "clips": [
      {"source": "theme.flac", "in": 120, "frames": 120}
    ]}
  ],
  "markers": [{"frame": 60, "label": "Close-up"}]
}
```

```bash
# With the Basaltwater Python package installed
basaltw-edit edit.json --output draft-01 --render
# From the checkout or the refreshed Basaltwater directory
python3 -m lib.edit_cli edit.json --output draft-02 --verify
# Audition the timeline before rendering pictures
python3 -m lib.edit_cli edit.json --output draft-03 --mix-only
```

- Use zero-based integer frame offsets. Each clip takes `frames` frames from
  `in` (default 0). Optional `at` places it on the timeline, defaulting to the
  previous end on that track. Gaps are allowed. Overlaps require separate tracks.
  List videos bottom to top. Audio mixes independently. To use both streams
  of a file, place a clip on each kind of track. Check combined levels.
- Each file clip can supply a bin `name` of up to 255 characters. Give each
  source one consistent name. The portable plan retains these names, defaulting
  to the original filename, so later revisions keep meaningful clip labels.
- Use a static PNG as a video source for replaceable transparent artwork.
  The editor checks that FFmpeg decodes the image (up to 32 megapixels),
  copies it once and keeps it as a still in the bin. Set the visible
  duration with `frames`.
- A video clip can use an editable `title` instead of `source` and `in`.
  Give it up to 128 characters of text, an on-canvas top-left origin (`x`,
  `y`) and a positive font size in project pixels. Optional `color` is
  `#rrggbb` and defaults to white. Set `bold` to `true` for a heavier weight.
  Titles use DejaVu Sans on a transparent background. Set `font` to a local
  family name such as `"Noto Sans"` to match existing artwork. Fonts stay on
  the workstation. Check availability, overlap, fit and legibility in the render.
- To soften footage behind a title, set `blur` on that video source clip
  to an integer Gaussian sigma of 1–100 pixels. This requires MLT's
  `avfilter.gblur`. The editable Gaussian Blur effect precedes Transform
  and Crop. Other trims and overlaid titles keep their sharpness.
- Input paths are absolute or relative to the plan. Use regular, self-contained
  MP4, WAV, FLAC or Ogg files with known stream durations and at most one stream
  of each kind. Prepare constant-rate clips starting at zero, at the project rate
  (24, 25, 30, 50 or 60 fps). The probe checks nominal and average rates,
  then orders video packets by presentation time. For MP4s whose edit lists
  round to milliseconds, the nearest whole frame count must still match the
  packet count. Only complete frames of audio can be used for trims.
  Timestamps must be within half a container tick of each frame boundary
  and packet durations within one tick.
  A missing timestamp, duplicate or gap fails before editing. The same checks
  apply to exports alongside a decoded picture count. Use a 720 or 1080 height
  for 16:9 progressive SDR.
- Limit plans to 1 MiB, 16 nonempty tracks, 600 seconds, 1024 unique
  marker positions, 1024 rectangle keys and 8 GiB of sources. End the last picture with the timeline.
  There is no separate clip count limit. For large review grids the tool passes
  the filter graph in a file, which requires FFmpeg with `-/filter:v` support.
  Track names and marker labels allow 128 characters. Markers are optional.
- Choose a new directory under an existing parent. Each source is copied once.
  Keep the complete private directory with its relative media links. Edit the
  copied `edit.json` and rerun to a new directory for a revision. Preserve
  human changes separately. Regeneration uses only the JSON plan.
- The command prints one JSON result. Check `ok` and the requested `verified`
  or `rendered` flag. A failure can leave a partial directory. Inspect the
  reported stage and artifacts. Use a fresh destination for the next run.
- `--verify` loads the generated project with an isolated offscreen Kdenlive
  configuration. `--render` also makes an H.264/AAC preview, checks decoded
  video count and dimensions and requested audio duration, and produces PNG
  grids. Read `review.json` for the marker labels and frame at each tile,
  left to right. The grids include every marker and the first, middle and
  last frames of each picture cut and all rectangle keys in timeline order, merging duplicates.
  The `holds` list identifies near-static spans by starting frame and length.
  FFmpeg samples at 320×180 with a −55 dB threshold for 100 ms. Inspect these
  at speed. Intentional pauses and still titles are common. Shorter duplicates
  or changes in a small area can escape this heuristic.
- For projects with editable titles, check `review.json` → `title_holds` for
  reading time in a preview, delivery or audio-only review.
  Each entry gives the track, text, starting `frame`
  and total `frames`. The longest uninterrupted stretch at 100% Transform
  opacity starts at `full_frame` and lasts `full_frames` (`full_seconds`).
  A title that never reaches 100% has a null start and zero hold. Adjacent
  matching titles on one track count together, including across camera cuts.
  These timings come from the plan. Check the video for cropping, movement,
  contrast and other layers obscuring the words.
- Use `--mix-only` on a project with audio to verify it, export `mix.m4a`
  with MLT's `melt` executable and check the decoded mix. This uses the
  delivery audio settings and the actual timeline trims, gaps and levels.
  Check `verified` and `mix_only`. The video flags `rendered` and `delivery`
  remain false. The report includes streams, markers and mix measurements.
  Recheck audio on the finished video after any changes.
- For audio exports, previews and deliveries, read `review.json` → `mix` to check the decoded
  soundtrack. Compare `integrated_lufs`, `loudness_range_lu` and
  `estimated_true_peak_dbfs` between cuts. Inspect peaks near or above zero
  and listen across `silence_intervals` (at least 250 ms below −50 dB).
  Channel and overall sample peaks and RMS levels help isolate imbalances.
  A silent peak reads as `null`. With no audio stream, `mix` itself is `null`.
  These measurements leave levels unchanged.
- For a 1920×1080 60 fps project with audio, replace `--render` with
  `--delivery`. This verifies the project and renders `delivery.mp4` directly
  from the timeline with a temporary private Kdenlive preset. It targets
  20 Mb/s H.264 High, 30-frame GOP, two B-frames, progressive limited-range
  Rec.709 4:2:0, fast start and stereo 48 kHz AAC-LC at 384 kb/s.
  Bitrates vary with content. Check `review.json` for the measured streams,
  holds and cut sheets. Use native 1080p SDR sources and inspect the color,
  motion and mix. Output tags alone cannot correct mismatched inputs.
- Open `draft.kdenlive` to continue editing. Import `markers.json` in the
  timeline Markers view. Kdenlive 26.12.0's verifier rejected an otherwise
  identical project containing embedded timeline guides. Retest that version
  issue before embedding markers. See [native checks](cachyos-media.md) for
  proxy, title, playback and hardware validation.

## Animate a split screen

Place this clip on a video track above a full-frame shot in a 720p plan.
The excerpt starts at source frame 120. Its center fills the left half for
40 frames, then the edge moves left to reveal the picture underneath.

```json
{
  "source": "wide.mp4", "in": 120, "frames": 60,
  "transform": [[0, -320, 0, 1280, 720], [39, -320, 0, 1280, 720], [59, -928, 0, 1280, 720]],
  "crop": [[0, 0, 0, 640, 720], [39, 0, 0, 640, 720], [59, 0, 0, 32, 720]]
}
```

Each optional effect accepts 1–64 integer keys of the form
`[frame, x, y, width, height]`. Start at zero within this clip and increase
through at most `frames - 1`. Motion is linear between keys and the last
value holds. Use one key for a fixed layout. Kdenlive's Transform positions
the 16:9 picture in project pixels, allowing negative positions and up to
four times the project dimensions. Crop by Padding then keeps an on-canvas
rectangle and makes the rest transparent. Both effects belong to this clip
only. They also work on titles and stills. Adjust them in the effect stack.

Transform keys accept an optional sixth integer for opacity, from 0 to 100
percent. Each omitted value means 100. For a 60-frame title at 720p, this
slides in while fading up, holds for 36 frames, then fades away in place.
Place the title on a track above the picture to reveal the footage beneath.

```json
{
  "frames": 60, "title": {"text": "Final", "font": "Noto Sans", "size": 60, "x": 80, "y": 500},
  "transform": [[0, -28, 0, 1280, 720, 0], [12, 0, 0, 1280, 720], [47, 0, 0, 1280, 720], [59, 0, 0, 1280, 720, 0]]
}
```

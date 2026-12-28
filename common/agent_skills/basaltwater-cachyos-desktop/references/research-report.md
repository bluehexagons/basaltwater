# Prepare and compare a private report

Start from the reviewed findings in your [research folder](research-workspace.md).
Keep the selection, draft, private evidence and delivery records outside
Git. Use stable IDs from your own notes. A project can supply its own style,
layout and PDF export. No repository or active desktop is required.

## Review one selection

Write a version 1 UTF-8 JSON file up to 1 MiB. Choose 1–100 findings.
Use the same workspace and subject IDs across revisions. Include tested
conditions, date, reproducible steps, eligible trials, the expectation and
its basis, observations, impact and limits. The text fields are literal
single lines of 1–4096 characters each. Use simple [IDs](research-map.md).

```json
{
  "schema_version": 1,
  "workspace_id": "personal-lab",
  "subject": "editor",
  "title": "Export dialog review",
  "findings": [{
    "id": "E1",
    "title": "Width label disappears",
    "build": "1.4, Linux, 2026-07-01",
    "impact": "The user cannot check the output size.",
    "steps": "Choose 800 px and reopen Export.",
    "expected": "The dialog shows 800 px as in the previous save.",
    "observed": "The width field was blank in two of three trials.",
    "limits": "The exported file dimensions were not checked.",
    "figures": [{
      "manifest": "width/manifest.json",
      "manifest_sha256": "REPLACE_WITH_DIGEST",
      "caption": "Width field after reopening Export."
    }]
  }]
}
```

Use an empty figure list for text-only observations. For a visual claim,
review each [literal crop](research-workspace.md#check-a-saved-image),
its context and the precise caption. Copy the verified `manifest_sha256`
into the selection. Relative paths start beside the selection. Keep
unreviewed captures out of the report. Do not substitute an unsupported
image for missing evidence. Identify the gap in the finding instead.

Use `sha256sum` to identify the exact reviewed selection bytes. Substitute
the digest for `DIGEST`. Choose a fresh private output folder.

```fish
basaltw desktop evidence report /absolute/private/selection.json \
  --reviewed-sha256 DIGEST --output /absolute/private/review-1 --json
```

The command rechecks literal crops and embeds opaque RGB pixels in a
self-contained `draft.html`. It strips PNG metadata and includes no
automatic paths or original frames. Each crop can be up to 16 MiB and
4 × 1024 × 1024 pixels. Use at most 64 figures and a 64 MiB draft.
Incorrect selection or image checks stop preparation. An interrupted
output without a final manifest is incomplete. Preserve it for inspection
and use a new path.

Inspect every figure and word, including visible names, chat, identifiers
and unrelated content. Captions and pixels can still expose private
information. Verify readability, text extraction, metadata and page
breaks again in any final PDF. Preserve the draft, its `manifest.json`,
returned `manifest_sha256` and the final export digest privately.

## Compare to an actual handoff

Use the revision identified by the owner or delivery record. When a
reviewed draft corresponds to that handoff, add the following arguments
to a new preparation with a new output path.

```text
--since-forwarded /absolute/private/review-1/manifest.json MANIFEST_DIGEST
```

The comparison checks the pinned manifest, prior draft bytes and subject.
It reports added, omitted, unchanged and changed IDs, the fields that
changed, title changes and reordering. Figure comparison includes ordered
captions and evidence digests. The private comparison is separate from the
draft. An omission says nothing about whether a defect was fixed.

For an earlier handoff without a draft manifest, review the actual packet
and record its SHA-256 and stable IDs in a version 1 index.

```json
{
  "schema_version": 1,
  "kind": "forwarded-index",
  "workspace_id": "personal-lab",
  "subject": "editor",
  "document_sha256": "REPLACE_WITH_DOCUMENT_DIGEST",
  "finding_ids": ["E1", "E2"]
}
```

Use `--since-forwarded INDEX.json INDEX_DIGEST --forwarded-document FILE`
with the original document up to 128 MiB. The index and document must both
match. Overlaps need `manual_comparison`. Check `not_indexed` against
unnumbered topics, alternate IDs and other channels before reporting a new
issue. An index cannot establish that text or evidence is unchanged.

If there is no known handoff, leave out the comparison. Record preparation,
owner forwarding, recipient acknowledgment and response separately. The
tool accepts your choice of baseline and never sends, uploads or marks a
draft as delivered.

# Static sites

## Verify a snapshot

```bash
basaltwater-web site doctor NAME --json
basaltwater-web site verify NAME --project . --output dist --json
```

For machine-readable addresses use `basaltwater-web routes --json`.
`site url`, `preview url` and `forward url` print text only.

Doctor checks readiness. Verify compares the private receipt, snapshot,
build tree and served HTTPS bytes. Substitute the actual project-relative
output or omit `--output` for the recorded tree. Hidden paths are checked
on disk only (`hidden_artifacts`). `--local-only` skips HTTPS.

A dirty or unknown revision leaves provenance open. Prebuilt output needs
independent evidence tying it to source. A missing receipt needs an authorized
publication. Never republish during a read-only check.

Check JavaScript, client routes, fragments and service-worker caches in the
intended browser under session rules. Confirm the underlying resource for
hash routes. Server trust covers only the server. Identify the affected
host before [CA enrollment](https://github.com/bluehexagons/basaltwater/blob/main/docs/services/client-ca-trust.md).

## Publish when authorized

Build after final edits. Publication atomically replaces a copy. Neither a
source edit nor a local build updates it. Use relative assets or the
`/sites/USERNAME/NAME/` base on shared HTTPS port 8443.

```bash
basaltwater-web publish site NAME --project . --build-script build:web --output dist
```

Omit custom options for automatic detection. If `node_modules` is absent,
publication installs dependencies unless `--no-install`. Check project Node
pins with `basaltw node doctor --project .`. The gateway selects an installed
runtime and the declared npm, pnpm or Yarn manager. Conflicts fail early.
Lockfiles select frozen installs. Without one, check Git status before and
after for new files.

If a packaging step creates the publishable tree, run it first. Publish
only that directory. Never expose a checkout because it contains an index.

```bash
basaltwater-web publish site NAME --project . --output dist --no-build --no-install
```

This path needs no Node runtime. [Verify](#verify-a-snapshot) before sharing.
Remove only on explicit request with `basaltwater-web site remove NAME --yes`.

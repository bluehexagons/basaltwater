---
name: basaltwater-godot-web
description: Validate Godot Web exports, refresh an authorized game site or verify gameplay.
metadata:
  managed-by: basaltwater
---

# Godot Web

Check `project.godot`, the Web preset, project command and matching engine
and `web_templates` in `basaltw agent doctor --capability development --json`.
Report missing tools. Install only within scope.

## Choose the delivery path

- **Local** — import if needed (`godot --headless --path . --import`),
  export to ignored output and run project checks. Stop for export-only work.
- **Existing site** — [match the route](../basaltwater-web-gateway/references/refresh.md).
  Names can repeat. Preserve the preset, profile and build mode.
- **Server** — use loopback and, for requested exposure, a
  [managed preview](../basaltwater-web-gateway/references/previews.md) with the `godot` profile.
- **Authorized snapshot** — from the project root with a lowercase name,
  use `basaltwater-web publish site GAME --profile godot --json`. For
  prebuilt output add `--no-build --output DIR` containing `index.html`,
  `index.js`, `index.wasm` and `index.pck`. Confirm source separately.

[Verify the site](../basaltwater-web-gateway/references/static-sites.md#verify-a-snapshot)
against the actual export. Doctor checks HTTPS, isolation and WASM MIME type.
For a [forwarded client link](../basaltwater-web-gateway/references/forwards.md#share-a-client-link)
resolve with `--client --profile godot`. Verify device access separately.

## Real-time and physics checks

Follow browser policy. Check canvas startup, console and input. Threads
and web GDExtension need isolation with compatible external assets.
Read bindings. Pause after a bounded action and verify simulation and timers
stop. Use [repeatable traces](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/godot.md#browser-and-physics-testing)
for collisions and motion. Test release with tracing off. Report host and gaps.

---
name: basaltwater-godot-web
description: Validate Godot Web exports, refresh managed game sites and check browser gameplay.
metadata:
  managed-by: basaltwater
---

# Godot Web exports

Check the project’s `project.godot`, Web preset in `export_presets.cfg`
and documented export command. On the managed VM, inspect
`basaltw agent doctor --capability development --json` for the selected engine
and `web_templates`. Report missing prerequisites. Install only within scope.

## Choose the delivery path

- **Local validation**. Use an ignored output directory. Run
  `godot --headless --path . --import` first if needed, then the project’s
  export and checks. Stop here for an export-only request.
- **Existing development site**. [Identify the route](../basaltwater-web-gateway/references/refresh.md).
  A live preview and a copied snapshot can have the same name. Preserve the
  recorded name, profile, preset and build mode.
- **Authorized static publication**. Use the shared HTTPS gateway. Run the
  first command below from the project root with the intended site name.
  For a completed export, add `--no-build --output exports/web` using the
  actual directory containing `index.html`, `index.js`, `index.wasm` and
  `index.pck`. Keep publication separate from local validation.
- **Long-running server**. Bind to loopback. For requested exposure use the
  [managed preview](../basaltwater-web-gateway/references/previews.md)
  with the `godot` profile. Leave Nginx, firewall and TLS policy intact.

```bash
basaltwater-web publish site GAME --profile godot --json
basaltwater-web site doctor GAME --json
basaltwater-web site verify GAME --project . --json
basaltwater-web site url GAME
```

Replace `GAME` with the lowercase site name. Doctor checks HTTPS, isolation
headers and WASM MIME type. Verify compares the snapshot with served bytes.
Use `--output DIR` to compare a separate local build. A prebuilt tree still
needs evidence tying it to the requested revision. Confirm the intended
[client URL](../basaltwater-web-gateway/references/refresh.md) before sharing.

## Real-time and physics checks

For rendered checks, follow the active browser policy. Verify canvas startup,
console errors and actual input. Threaded and web GDExtension exports need
cross-origin isolation, including compatible external assets. Report the
browser host and coverage. Server trust cannot establish client trust.

For gameplay, read bindings and pause behavior first. Pause after a bounded
action and check that simulation and timers stop before inspecting stills.
For movement or collision claims use the [physics trace recipe](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/godot.md#browser-and-physics-testing)
with repeatable inputs. Check the ordinary release with tracing off.

# Blender workflows

Setup `--blender` installs the newest stable release from blender.org and a
weekly timer updates it, including to new feature versions. Check
`blender --version` before using version-specific APIs. Installation or PATH
discovery does not verify rendering.
[Updates, rollback and project pins](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/blender.md)

If the command reports 4.3 or earlier, the host still has Debian's package. It
cannot open files saved by Blender 5 and fails with `incomplete header, may be
from a newer version of Blender`. The file is not corrupt. Ask an administrator
to rerun setup with `--blender`. Before you save a shared asset in Blender 5,
check that everyone who needs it can open that version.

The release bundles Python, NumPy and Draco. Preserve a project's
`KHR_draco_mesh_compression` requirement, and confirm the exported file declares
it and imports again. A CPU render does not exercise import or export.

## Open a model on the desktop

Wait for the document's file name. Blender first shows a window titled
`(Unsaved)`, so waiting for `Blender` returns before the model loads.

```bash
basaltw desktop exec --wait-window model.blend --timeout 45 -- \
  blender /absolute/project/model.blend
```

Take a screenshot before you send a shortcut. A startup screen covers the
viewport on the first launch of each feature version, including one that the
weekly update installed. While it is open, Blender ignores viewport shortcuts
and input commands still report success. Move the pointer over the viewport,
press Escape and confirm that the screen is gone.

Leave the buttons on that screen to the profile's owner. Escape keeps the offer
to import earlier preferences for the next launch. **Save New Preferences**
removes the offer. **Continue** opens a second startup screen, which needs its
own Escape.

## Touch up models on the desktop

Agentic native editing is a primary use case on desktop VMs: model touch-ups,
material and UV adjustments, scene assembly and asset preparation. Use this
skill's shared-desktop lifecycle, observation and control rules. Complete these
tasks autonomously by default; use human-handoff rules only for a requested
transfer of control.

Work in a task copy or versioned `.blend` file. Inspect the model and its
dependencies first; preserve object identities, hierarchy, modifiers,
materials, UVs and rigging as appropriate to the requested change. Use the
project's intended preferences, add-ons and embedded-script policy.

Use native selection, viewport inspection and editing for visual work, and
`bpy` where it makes scene changes repeatable. Check the active editor, object
selection and mode before shortcuts or context-sensitive operators. Blender's
custom UI can be absent from AT-SPI; fresh application screenshots and desktop
input remain usable. Inspect geometry or materials from task-relevant views.

For an exact move, keep the pointer over the viewport and send `g`, an axis
key such as `x`, the distance as text, then Return. The viewport header shows
the pending value before Return.

For Blender's Python Console, use `desktop input ... text --delay-ms 10`:
the default fast typing can drop characters in long commands. Write longer
trusted operations to a script file and type a short loader command. Inspect
the entered command before Return, then verify the script's output or saved
artifact. Paced input checks human control state/revision, session and geometry
between characters;
if it fails, inspect the partial command before retrying. Allow at most 20
seconds per paced entry and use shorter commands as needed.

Save a checkpoint and reopen the saved task copy to verify the edit and required
dependencies. Verify exports when requested and retain useful before/after
viewport evidence. Report the saved/exported paths, edits and validation results
to complete autonomous work; do not wait for human review unless requested.
For a requested handoff, leave the working scene available. The human uses
Take control, or explicitly approves a transition to human override. Desktop
readiness includes this
edit/save/reopen workflow; a CPU render alone leaves it unverified.

## glTF/GLB and OBJ/MTL interchange

Import, touch-up and export of these formats are core workflows. Keep a `.blend`
working copy and preserve the project's required deliverable format. A CPU smoke
render does not test import/export or texture dependencies.

- **glTF/GLB:** use the bundled glTF add-on.
  A separate `.gltf` can reference buffers and images: deliver all companions
  with working relative paths. Check materials, UVs, axes, scale and required
  rigging, animation or extensions. Bake unsupported procedural materials when
  the project requires equivalent texture appearance.
- **OBJ/MTL:** use the built-in importer/exporter. Blender 4 and 5 expose
  `bpy.ops.wm.obj_import` and `bpy.ops.wm.obj_export`, rather than older
  `import_scene.obj`/`export_scene.obj` recipes. Export selected meshes with
  explicit UV, normal, material and modifier settings. `path_mode='COPY'` can
  collect textures; check the actual output. Deliver the `.obj`, referenced
  `.mtl` and images together; inspect `mtllib`, `usemtl` and MTL texture paths.
  OBJ is static geometry with limited material properties; keep rigging,
  animation, modifiers and full shader graphs in the `.blend` source.

Reimport into a fresh scene from a relocated copy of the export directory so
missing files or dependencies on the original workspace cannot go unnoticed.
Compare evaluated shape, sampled UV placement, normals, material assignments
and texture appearance, then inspect the imported model in the native viewport.
Vertex counts can change due to triangulation or UV/normal seams; use geometry
and visual checks rather than exact counts. Preserve companion files and report
the deliverable directory. Qualify the consuming application when its material
or extension support affects the result.

## Establish a CPU baseline

For a deliberate rendering check, run `basaltw agent blender smoke --json`.
It creates a small bundled Cycles CPU scene, uses two render threads and a
fixed seed, and isolates user configuration, scripts, data and cache paths.
The result points to a private directory containing `scene.blend`, `render.png`,
`settings.json`, `blender.log` and `report.json`. Inspect the image and logs.
`--output NEW_DIRECTORY` requires an existing parent and refuses an existing
destination; `--timeout` accepts 1–600 seconds, default 120. Failures retain
available evidence and exit nonzero. This fixture is intentionally low quality
and does not establish desktop, Eevee, add-on or GPU readiness.

Emulated graphics can render in software. Cycles CPU is a useful first check;
Eevee may need much longer to initialize a graphics context and compile
shaders. EGL warnings can accompany a successful fallback. Evaluate the exit
status, actual output and logs together; do not force a GPU backend just to
silence a warning. Blender 5.3 and later draw with Vulkan by default, including
Mesa's software driver. If a window stays blank, compare with
`blender --gpu-backend opengl`. Preserve a project's established
renderer when testing its output.

## Automate project scenes

`basaltw agent blender inspect SOURCE` accepts `.blend`, OBJ, glTF/GLB and
declarative scene assemblies. For a blend, pass `--scene "Scene Name"` to
inspect a scene other than the saved active one. Missing object errors identify
the active scene and any other scenes containing those objects. Save or reuse
orthographic cameras and section planes with `--view-plan`, add
`--material-slots` to see slot assignments,
and use `--close-ups` for overlap, support, topology or opt-in UV findings.
See the shared
[inspection contract](https://github.com/bluehexagons/basaltwater/blob/main/common/agent_skills/basaltwater-cachyos-desktop/references/blender.md#render-and-compare)
for assembly transforms, companion hashes, limits and diagnostic views. These
background checks leave UI, textures and consumer appearance unverified.

Blender processes arguments in order: load the scene before output overrides
and put the render operation last. For example:

```bash
blender --background --disable-autoexec /absolute/project/scene.blend \
  --render-output /absolute/artifacts/render- --render-format PNG --render-frame 1
blender --background --disable-autoexec /absolute/project/scene.blend \
  --python-exit-code 1 --python /absolute/project/capture.py
```

Put `--python-exit-code 1` before `--python`; otherwise script errors can leave
a zero process exit status. `--disable-autoexec` blocks automatically embedded
Python and scripted drivers, while an explicitly supplied script still runs.
A trusted project requiring scripted drivers needs an explicit execution policy.
Record version, scene, camera, frame, resolution, engine, device, samples and
seed alongside the PNG. Use `basaltw agent visuals compare` for image evidence;
a project harness with `visuals capture` can compare isolated Git revisions.
Compare decoded pixels rather than whole-file hashes: Blender PNG metadata can
include scene paths, dates and timings even when repeated renders look identical.
Review that metadata before sharing captures.

Blender's `bpy` uses the Python bundled with the release. Project virtual-environment
packages are not automatically available; inspect `sys.version` and `sys.path` inside Blender
and follow the project's Blender dependency recipe. Use absolute output paths
and resolve external assets relative to the blend file when necessary.

## Isolate disposable UI experiments

For disposable UI experiments, point `BLENDER_USER_RESOURCES` at a new private
directory. It holds preferences, scripts and extensions, so the owner's profile
stays unchanged. Add `--factory-startup` and `--disable-autoexec` as needed.

```bash
basaltw desktop exec --wait-window model.blend --timeout 45 -- \
  env BLENDER_USER_RESOURCES=/absolute/private/profile \
  blender /absolute/project/model.blend
```

Keep ordinary project launches on their intended preferences and add-ons. Close
only your own test windows, inspect unsaved-work dialogs, and leave the shared
session running. Blender saves the last scene to `/tmp/quit.blend` when it closes.

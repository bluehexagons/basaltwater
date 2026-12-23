# Blender models, interchange and renders

Use the native `blender` selected by `--blender`; setup also selects `libdecor`
for Wayland decorations. Updates stay with CachyOS. Check `blender --version`
before using scene APIs, since updates include new feature versions.
On the tested Blender 5.2.2, system Python and `python-numpy` are available;
NumPy is a native Blender package dependency. Query `sys.version`, `sys.path`
and NumPy inside Blender when diagnosing an add-on. A project virtual
environment is not automatically used by `bpy`.

## Edit, save and reopen

Work in a task copy or versioned `.blend`. Inspect existing objects, hierarchy,
modifiers, material nodes, UVs, rigging and external references before the edit.
Preserve those identities/dependencies as appropriate to the requested change.
Launch with `blender /absolute/project/model.blend` in KDE for native work.
Wait for a window title with the file name. The first launch of each feature
version opens a startup screen that blocks viewport shortcuts. Press Escape to
close it and confirm with a capture. Leave its import and save buttons to the
owner: saving new preferences removes the offer to import earlier ones.
Blender 5.3 and later draw with Vulkan by default. If a window stays blank,
compare with `blender --gpu-backend opengl`.
Combine task-relevant viewport inspection with trusted `bpy` scripts for
repeatable geometry, material and scene changes. Check selection, mode and
active editor before context-sensitive operators or shortcuts.

For scripting, a background operation can load the working file and save a new
checkpoint without controlling a desktop window:

```fish
blender --background --disable-autoexec /absolute/project/model.blend \
  --python-exit-code 1 --python /absolute/project/touchup.py
```

Put `--python-exit-code` before `--python`, so Python exceptions fail the
command. `--disable-autoexec` prevents automatic embedded Python and scripted
drivers; the explicitly supplied script still runs. Use the project's chosen
execution policy when it needs trusted drivers or add-ons. Long UI console
operations should load a script through a short, inspected command; rapid
typing can lose characters. Use pacing if the available native tool supports it.

Save, reopen and check the requested changes and required external assets.
Blender 5 compresses saved `.blend` files by default: a missing plaintext
`BLENDER` header does not establish corruption. Reopen with Blender; preserve
the project's chosen save format and version compatibility. The bundled smoke
fixture explicitly disables compression for its header check.

## Textured glTF/GLB and OBJ/MTL

Keep a `.blend` working source and export the project's required format. Check
materials, UVs, scale, axes, evaluated geometry and required animation/rigging.
Procedural shaders may need baking to textures for the consumer. For a selected
static mesh in a trusted script:

```python
bpy.ops.export_scene.gltf(
    filepath="/absolute/export/model.gltf", export_format="GLTF_SEPARATE",
    use_selection=True, export_apply=True,
    export_draco_mesh_compression_enable=False,
)
bpy.ops.wm.obj_export(
    filepath="/absolute/export/model.obj", export_selected_objects=True,
    apply_modifiers=True, export_uv=True, export_normals=True,
    export_materials=True, path_mode="COPY",
)
```

Use a new export directory and confirm operator completion and output files.
Separate `.gltf` needs its buffers and images; `.glb` may still have project
dependencies worth checking. OBJ needs the referenced `.mtl` and images with
working relative paths. Inspect `mtllib`/`usemtl`, texture references and copied
files. OBJ is static geometry with limited material properties; it cannot carry
a Blender rig, animation, modifier stack or arbitrary shader graph.

Reimport from a relocated copy into a fresh scene so original workspace paths
cannot mask missing companions. Compare evaluated shape, UVs, normals and
material assignments; seams/triangulation can change vertex counts. Image data
can load lazily: force pixel access or render before treating `image.has_data`
alone as a missing-texture result. Inspect textured appearance in the native
viewport or a deliberate render and in the consuming application when available.

When a project requires `KHR_draco_mesh_compression`, verify the installed
extension, exporter settings, artifact and fresh import together. Blender may
log `MeshOptimizer is not available` for an optional bridge during an otherwise
successful export. Do not silently drop a compression requirement, replace the
native package or install unrelated libraries to suppress warnings.

## Render and compare

For structured asset observations, run:

```fish
basaltw agent blender inspect /absolute/project/prop.blend \
  --object Body --object Attachment --intersect Body Attachment \
  --render-views --timeout 300 --json
```

Inspection also accepts `.obj`, `.gltf` and `.glb`, importing them into an empty
factory scene with Blender's default import axes/units. Use `--dependency FILE`
for each external buffer, MTL and texture to hash it before and after the run.
Only declared files are hashed; geometry import does not prove textures loaded
or that a consumer uses the same axes/materials. Retain the relocated reimport
and consumer checks above.

For a `.blend`, use `--scene NAME` and `--view-layer NAME` to select the scene
and viewport dependency graph. The report records both names. If an explicitly
requested mesh is outside the graph, inspection fails with the affected mesh
names. An unrestricted inspection inventories those meshes with
`evaluation_status: "unavailable"` and omits them from diagnostic renders.
If the layer has no evaluated meshes, a view render fails and keeps the
inventory in `inspection.json`.

When requested objects are in a different scene, `inspection.missing_objects`
lists their individual locations and `inspection.matching_scenes` lists scenes
containing every requested object. Use the printed retry command or the
`retry_argv` array in JSON. The retry keeps the inspection options and uses a
fresh managed output directory. It keeps an explicit view layer when a
matching scene has it and otherwise uses the scene's default layer.

For project-owned scene assemblies, pass a version 1 JSON file:

```json
{
  "version": 1,
  "parts": [{
    "name": "prop",
    "source": "exports/prop.glb",
    "matrix": [[1,0,0,0], [0,1,0,0], [0,0,1,2], [0,0,0,1]]
  }]
}
```

Each of up to 64 uniquely named parts imports OBJ/glTF/GLB below the assembly
directory. The optional row-major affine matrix transforms imported roots,
preserving child hierarchy; identity is the default. Object names become
`part:ImportedName` (at most 63 UTF-8 bytes). Inspect once to inventory names,
then designate pairs. The assembly, geometry files and declared companions
are hashed in `input_sha256`. Project procedural assemblies can instead save a
`.blend` checkpoint through a declared `visuals check` recipe and inspect that
checkpoint; the shared inspector does not execute assembly scripts.

`--support Prop Floor --support-tolerance 0.001` casts world -Z rays from
vertices within tolerance of Prop's lowest Z, starting one tolerance above each
vertex. It reports minimum/maximum signed vertical gap, gaps above tolerance,
missed support rays and sample truncation (4096 vertices per pair). Units are
Blender world units. Rotate a Y-up consumer assembly explicitly before checking.
This detects sampled floating bases or missing support, and complements
`--intersect`; it cannot prove stability, detect all penetrations, or cover
overhangs away from the sampled base. Empty meshes remain unverified. Inspection
success means observations completed, even when gaps/intersections are present.

This opens the source without auto-executing embedded scripts, using private
configuration and a background factory session. It never saves over the source.
`report.json` retains the source hash and outcome; `inspection.json` records
scene/frame, transforms, modifiers, source selection, evaluated bounds, material
slots/face counts, UV layer names, vertex-connected islands and their world
bounds, boundary/nonmanifold/loose edges, zero-area faces and zero-length normals.
Selection indices refer to the source mesh; topology and overlap indices refer
to evaluated viewport meshes. Render-only modifiers can differ. Instances are
not expanded. Inspect exact scene mesh names, restricting large assets with
repeatable `--object`. Selected non-mesh objects receive transform inventories.

`--render-views` creates front (-Y), rear (+Y) and underside (-Z) orthographic
views at a shared frame and framing, in solid, wire, face-orientation and island
modes. The CPU diagnostic materials replace original appearance in a separate
scene. Wire shading includes Cycles triangulation; orientation is blue for
front-facing and red for back-facing surfaces, not an outward-normal verdict.
Island views highlight components after each object's largest component in
orange, along with faces in non-intentional designated overlaps. Intentional
parts can also be disconnected. `diagnostics.blend` retains the diagnostic scene
and source scenes for further inspection. No live viewport overlay is toggled.

`--material-slots` adds a materials view to each camera. Colors are keyed by
zero-based evaluated material slot index and stay consistent when the slot
order stays fixed. Faces on meshes without slots appear gray. The
`material_colors` array in each object's evaluated record gives the linear RGBA
colors in the same order as `materials`, including empty slots.

### Lock framing across revisions

Keep the `views.json` from a baseline render and pass it to later inspections
with `--view-plan VIEWS.json`. The command renders those cameras directly.
An optional `--size` overrides the plan's square resolution. A project can
also write a version 1 plan (64 KiB maximum) with 1–12 uniquely named views.
Names are 1–40 lowercase ASCII letters, digits, hyphens or underscores and
start with a letter or digit. All coordinates and distances use Blender world
units.

```json
{
  "version": 1,
  "size": 512,
  "views": [{
    "name": "attachment-section",
    "position": [0, -7, 1],
    "target": [0, 0, 1],
    "ortho_scale": 3.5,
    "section": {"point": [0, 0, 1], "normal": [0, 1, 0]}
  }]
}
```

Omit `section` for a full view. A section retains geometry on the plane and
on its normal's side. Cuts have open faces and affect only that view's rendered
copy. Geometry observations and the source blend use the full meshes. The
optional `clip_start` and `clip_end` bound the camera's visible depth and must
straddle its target distance. By default near is the greater of 0.000001
and target distance divided by 3000, and far is ten thirds of target distance.
Blender determines camera roll from the look direction using its Y-up track
rotation. The image records retain the applied camera transform, clipping,
section, and the evaluated frame and subframe. Store plans with the project
when they contain reusable public settings. Keep private scene coordinates
and generated evidence outside Git.

### Locate mesh and UV findings

`inspection.json` includes `findings.items` with each finding's object name,
evaluated face/edge/vertex index, world-space center and bounds, and material
slots. Edges and vertices list adjacent slots, and loose features can have
none. Findings include boundary, loose and nonmanifold edges, marked seams,
degenerate faces, a representative face or vertex on each smaller island,
non-intentional overlap faces, and sampled support gaps and misses. Overlap
and support findings name the other object. Findings are
observations for review. A marked seam or boundary can be intentional.

Use `--close-ups 12` to render the first 12 findings, up to 32 per run.
To render specific findings, repeat `--close-up FINDING_ID` with IDs from
the report. Rerun against the same source, object selection and check
settings since IDs are assigned for each inspection.
Each rendered finding links its PNG in `close_up`. Orange marks the location
and highlights the flagged face or edge on the evaluated mesh. Overlap close-ups
show the other surface in wireframe, and support close-ups show the support
mesh and mark the measured gap. Close-ups use local framing without applying
the overview section plane. The finding list
takes turns across kinds, retains at most 64 samples per kind and 256 total,
and gives total counts and a truncation flag. Restrict `--object` when focusing
on a particular mesh, and include both objects for designated pair checks.

Use `--uv-settings UV.json` with a project-owned version 1 JSON object
(64 KiB maximum). Specify an exact layer name and at least one tolerance.

```json
{
  "version": 1,
  "layer": "UVMap",
  "max_stretch": 1.5,
  "texture_size": [1024, 1024],
  "density_range": [180, 220]
}
```

Stretch is the ratio of maximum to minimum directional scale within each
evaluated triangle, where 1 means uniform scale. With `texture_size`, stretch
is measured in texel space, which accounts for rectangular textures. Density
is the square root of texel area divided by world-space area, in texels per
world unit. `density_range` requires `texture_size`. The dimensions describe
the project's intended texture for the inspected meshes. Missing layers,
zero world-space areas, collapsed UVs and non-finite UV coordinates are
reported separately. UV findings identify the evaluated triangle and its
parent face. These measurements use
mesh UVs independently of shader mapping or texture loading.

### Interpret the observations

`--intersect A B` checks designated evaluated world-space surfaces using BVH
overlap. `--allow-intersection A B` records an intentional pair already designated
by `--intersect`; it suppresses that pair's orange highlight, retaining counts.
Overlap is an observation, not a defect classification. Containment, coplanar
duplicates, tiny protrusions, clearances and consumer appearance need additional
review. Pair tests above a two-million triangle-pair budget are explicitly
unverified; source evaluation is limited to one million vertices/edges/faces
combined and 256 objects. Component records retain at most 64 bounds and
selection/overlap samples at most 1000 indices/pairs, with truncation flags.

Optional render failure retains geometry observations and a failed report.
Successful inspection does not mean an asset passed visual review. Include
silhouettes, undersides, attachment junctions and close-ups in the project-owned
batch manifest for `basaltw agent visuals batch`; compare observed camera
position, target, orthographic scale, clipping, frame, resolution and diagnostic
mode across runs. Use the saved view plan when revisions change the bounds.

`basaltw agent blender smoke --json` uses private configuration/scripts/data,
cache and temporary paths to render a bundled 128x128 Cycles CPU scene. Inspect
its PNG, scene, settings and log. UI, Eevee, GPU and asset interchange remain
separate checks. Use the project's established renderer/backend for project
captures; hardware presence does not establish CUDA/HIP/OneAPI support.

```fish
blender --background --disable-autoexec /absolute/project/scene.blend \
  --render-output /absolute/artifacts/render- --render-format PNG --render-frame 1
```

Load the scene first, override settings afterward, and render last. Record
version, camera, frame, dimensions, engine, device, samples and seed. Compare
decoded pixels with `basaltw agent visuals compare`; PNG paths/dates/timing
metadata can vary even with identical pixels. A project harness can use
`visuals capture` for repeatable revision comparisons.

For disposable UI checks isolate `BLENDER_USER_CONFIG` before factory startup
or completing Quick Setup. Background testing should also isolate
`BLENDER_USER_SCRIPTS`, `BLENDER_USER_DATAFILES`, `XDG_CACHE_HOME` and temporary
files. Ordinary work may require configured add-ons; factory startup is not
the default project workflow. Close only the task's test instances.

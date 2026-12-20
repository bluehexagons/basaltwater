# Visual review recipes and tool preflight

The [visual recipe runner](../workstations/visual-comparison-capture.md) supports
a retained gallery and optional tool-version preflight. Existing fixtures cover
saved image and sequence replay, bounds and failure reporting, and a Debian
Blender CPU render passed with the selected executable.

1. **Consumer pilot:** run the Antistatic recipe with
   [gallery output](../workstations/visual-comparison-capture.md#review-a-recipes-captures).
   Exercise fixed poses, a motion sequence, unchanged replay settings and one
   deliberately changed setting. Verify the source, representative crops
   and sequence pair IDs. The consuming project owns the assertions and
   setting semantics. [Antistatic plan](https://github.com/bluehexagons/antistatic/blob/main/docs/plans/material-authoring-review.md)
2. **Tool selection:** on CachyOS, verify the exact checked path is invoked for
   two installed Blender selections and that a deliberate mismatch prevents
   rendering.
3. **Repeat on another hardware renderer:** run the same reviewed recipe and
   revision. Record the renderer actually used and maintain separate environment
   and capture evidence. Consider additional orchestration only if the pilot
   establishes a concrete missing capability.

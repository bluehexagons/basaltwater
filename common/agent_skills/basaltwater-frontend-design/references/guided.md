# Guided design review

Use the section that fits. Start from the actual brief. An existing design
system, supplied mockup and open-ended concept need different decisions.

## Establish a direction

- **Existing product** — enter through the usual route. Compare the nearest
  working screen. Find the source of its typography, spacing and interaction
  states. Change a shared component only after checking other uses.
- **Reference** — match the viewport, content, fonts and assets. Identify
  alignment lines, relative scale, density, crop and the reading order.
  Translate those relationships into layout rules. Infer missing states
  from the product and flag consequential assumptions.
- **Open brief** — make one consequential choice tied to the subject. A
  concert listing might lead with date, venue and availability in aligned
  rows. A performance archive might lead with a full-width recording and
  a quiet transcript. Test the direction with real titles and imagery.
  Keep interface copy about the visitor's task.

## Compare what changed

1. Pick the busiest meaningful state and the same state at a constrained
   size. Use a stable fixture. Match theme, zoom, platform and loaded fonts.
   For Basaltwater manifests use the [capture gallery](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/visual-comparison-capture.md#review-a-recipes-captures).
2. Examine the whole composition first. Identify what dominates, what looks
   interactive and what gets lost. If the preview ends mid-row, open that
   file alone at its original dimensions and check the bottom edge. A viewer
   can truncate a complete image. Check repeated values against the same
   item in the reference, including unselected rows.
3. Exercise the same flow with the relevant keyboard, touch or controller
   input. Check the semantic name, selected state and destination separately
   from the visual comparison. A clean screenshot can hide a dead control.
4. Reproduce the worst mismatch, fix its cause and repeat the same comparison.
   Check a neighboring state. If only captures are available, describe
   the visible issue and leave interaction claims open.

## Example with a constrained screen

A ticket list looks balanced on desktop. On a phone, a long venue pushes
the purchase link out of view. Check whether a grid track is reserving the
unbroken title width. Let the title wrap and put venue information beneath
it at the width where the collision starts. Keep the date and action easy
to scan. Test a short title too. Follow a sold-out entry, return to the list
and verify that selection and focus still make sense.

[Responsive reference workflow](https://learn.chatgpt.com/use-cases/frontend-designs)
· [Consistent visual comparisons](https://playwright.dev/docs/test-snapshots)
· [Accessible structure](https://playwright.dev/docs/aria-snapshots)

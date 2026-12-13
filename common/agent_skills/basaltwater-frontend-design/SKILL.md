---
name: basaltwater-frontend-design
description: Design or review interfaces for websites, web apps, mobile, Godot and desktop software.
metadata:
  managed-by: basaltwater
---

# Frontend design

Identify the user's task and what they need to notice or do first. Inspect
the project's design guidance, components and tokens. Choose the relevant
surface, including a second one only when the workflow crosses that boundary.

| Surface | Focus |
| --- | --- |
| [Website](references/websites.md) | Content hierarchy, imagery, navigation, deep links |
| [Web application](references/web-applications.md) | Dense data, forms, URL state and failure recovery |
| [Installed mobile app](references/mobile-applications.md) | Keyboard, gestures, interruptions and adaptive layout |
| [Godot game](references/godot-games.md) | HUD readability, scaling, input and focus during play |
| [Desktop software](references/desktop-software.md) | Windows, native dialogs, shortcuts and unsaved work |

For an existing interface, enter through the normal workflow. Capture the
starting state when it helps comparison. For a supplied design, preserve its
hierarchy and infer missing states from nearby screens. For a new direction,
choose composition, typography and palette around the subject and real content.

Use existing assets and controls where they fit. Make priority clear through
scale, alignment, spacing and contrast. Keep essential actions available with
supported inputs, visible focus and meaningful labels. Use motion to signal
change and respect reduced-motion preferences.

## Verify and iterate

- Exercise the main action and a relevant recovery path. Check the resulting
  state, including persistence where expected.
- Inspect the rendered result at intended size and under a real constraint.
  Match data, dimensions and state before comparing. Use sequences for motion
  or timing. For Basaltwater batch manifests use the [capture gallery](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/visual-comparison-capture.md#review-a-recipes-captures).
- Tie findings to observed behavior and user impact. After a fix, revisit the
  affected state and a neighboring screen using the same component. For an
  iteration request, continue while material improvements remain in scope.
- Follow session tool policy. When only tests, captures or previews are
  available, identify what they establish and which workflows remain untested.

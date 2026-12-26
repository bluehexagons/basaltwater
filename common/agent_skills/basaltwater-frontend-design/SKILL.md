---
name: basaltwater-frontend-design
description: Design, restyle or review websites, apps, game interfaces and desktop software, from visual direction and copy to matching a reference.
metadata:
  managed-by: basaltwater
---

# Frontend design

Follow the user's words first, then a supplied reference, then the project's
design system. They outrank every default here, including the list of looks
to avoid. Use your own judgment for what they leave open.

## Choose a direction

- Name the subject, the audience and the screen's one job. If the brief
  leaves these out, choose them and say so.
- Take color, type, imagery and wording from the subject's own world, such
  as its materials, places, tools and signs.
- Before coding new work, settle four to six named colors, one or two
  typefaces with a size scale, the layout and one memorable element.
  Replace any part that would suit an unrelated product just as well.
- Put the boldness in that one element and keep the rest quiet.
- In an existing product, reuse its tokens and components and compare a
  neighboring screen. Change structure before style.
- When the user wants options, vary structure as well as color. Wireframes
  are faster to compare than finished pages.

## Leave out the usual defaults

Without direction, models return to the same few looks. A general aim to
avoid a generic look only swaps one for another, so check for these by name:

- Cream or beige with a display serif and terracotta. Near-black with one
  neon accent. Purple gradients. Newspaper columns with hairline rules.
- Small labels above headings, tracked capitals, monospace labels, 01/02/03
  on items that have no order, badges and pills that carry no state.
- One italic or colored word in a headline, details strung together with
  middle dots, arrows added to link text.
- Identical rounded cards, cards inside cards, one soft shadow on
  everything, a strip of statistics under the hero.
- Sections that fade and slide in, cards that all move on hover, idle loops.
- Invented metrics or testimonials, fake live indicators, slogans.

Look at the first render for whatever replaced them.

## Write the interface

Keep text that informs, guides or was asked for. Use the reader's words and
let a control say what it does. An action keeps its name throughout, so
"Publish" leads to "Published". Errors say what happened and how to fix it.
Empty screens offer the next step.

## Finish the work

- Make the main action and its recovery work with real controls. Cover phone
  width, keyboard use, visible focus, contrast, accessible names and
  reduced motion. One serious failure here outweighs good styling.
- Inspect the render at its intended size and under a real constraint. Treat
  the first working version as a draft. Name its weakest parts and what each
  should become, then revise. Judge whether it holds together and belongs
  to this subject before polishing details.
- To match a reference screenshot or mockup, view it beside the render at the
  same viewport, state and pixel density. Match background, type, spacing,
  imagery and copy before adding ideas. From loose inspiration, borrow
  principles only.
- Models rate their own work generously. Where delegation is authorized, have
  a fresh reviewer critique work people will see. Two rounds usually suffice.
  When asked to iterate, continue while material improvements remain.
- Rank defects by impact. Retest each fix and a neighboring state. Report
  what is still weak and what needs a live check.

Read the guide for the surface before building:
[Websites](references/websites.md) · [Web apps](references/web-applications.md) · [Mobile](references/mobile-applications.md) · [Godot](references/godot-games.md) · [Desktop](references/desktop-software.md).
See [worked examples](references/guided.md) for revising a plan, reviewing captures and testing live updates.

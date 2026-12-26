# Web applications

## Design around a complete task

- Open a dashboard, editor or tool in its working state, without a marketing
  page in front. Design the main screen for one realistic task, such as
  finding a record, editing it and confirming the result. Leave out panels,
  tabs, metrics and filters that only advertise features.
- Give the workspace most of the space. Group with alignment, whitespace and
  dividers before adding cards. Use tables to compare records, lists to scan
  and detail views when an item needs its own context.
- Set type for controls, tables and toolbars on purpose. A quiet sans family,
  a few sizes and tabular figures suit dense screens. Reserve color for
  status, selection and the primary action.
- Use tabs, a segmented control, radios or a select to choose a mode. A row
  of separate buttons reads as several actions.
- Use representative data and handle the states the flow can reach, such as
  a first visit, no results, loading, validation errors and failed requests.
  Preserve input and selection through recoverable failures.

## Behave as people expect

- Keep filters, tabs, pages and open panels in the URL where the project
  supports it. Preserve browser Back and opening links in a new tab.
- Leave Submit enabled until the request starts, then show progress and
  prevent duplicates. Put errors beside their fields and focus the first.
  Allow paste. Confirm a destructive action or offer undo.
- Use native links, buttons, form controls and tables where they fit. For
  custom widgets follow the applicable keyboard pattern and return focus
  from overlays. Give drag and swipe a click and keyboard alternative.
- Handle short, long and missing text. Format dates and numbers for the
  reader's locale.

## Exercise the workflow

Try the main task and a relevant recovery path. Check dense data at
constrained widths, keyboard traversal, and touch or zoom when relevant.
Rendered inspection and functional assertions catch different faults.
Assert outcomes through the controls and content a user sees.

For a settings form, reject a save in the test fixture. Check that the draft
survives, the error is announced and the user can reach Retry. Save again
and reload. For competing requests, resolve an older response last and
check that it cannot overwrite newer input.

For a vertically scrolling web UI, test [reflow at 320 CSS pixels](https://www.w3.org/WAI/WCAG22/Understanding/reflow.html)
or the equivalent zoom. A comparison grid may need two dimensions. Keep
that scrolling local and check that a sticky action bar leaves the
[focused control visible](https://www.w3.org/WAI/WCAG22/Understanding/focus-not-obscured-minimum.html).

See [Vercel's interface rules](https://github.com/vercel-labs/web-interface-guidelines/blob/main/command.md),
[OpenAI's app builder skill](https://github.com/openai/plugins/blob/main/plugins/build-web-apps/skills/frontend-app-builder/SKILL.md),
[ARIA Authoring Practices](https://www.w3.org/WAI/ARIA/apg/practices/read-me-first/)
and [Playwright's testing guidance](https://playwright.dev/docs/best-practices).

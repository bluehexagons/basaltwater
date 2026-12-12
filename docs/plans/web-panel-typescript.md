# Web panel TypeScript conversion

**Ready to start.** Use strict TypeScript and the TypeScript compiler directly.
The first change should deliver the GitHub repository picker through the
existing panel script URL. No production scripts have moved yet.

## Scope and ownership

Python continues to render pages, authorize requests, validate submissions
and own operations. TypeScript owns browser interactions. Keep the current
forms and navigation usable with scripts disabled. Preserve the
[live status contract](../services/web-panel-overview.md#automatic-status-updates),
including passive reads, bounded polling, pause and recovery.

| Source today | Proposed ownership |
| --- | --- |
| [Refresh script](../../common/service_tools/web_panel_refresh.py) | Independent browser entry points for the GitHub picker, publishing interactions, dashboard status and small page enhancements. Serve them together at `/assets/panel-refresh.js`. |
| [Certificate installer](../../common/service_tools/web_panel_ca_ui.py) | One inline entry point. Keep platform presets and command templates in Python. |
| [Proxmox views](../../common/service_tools/web_panel_proxmox_views.py) | One inline entry point for address copying on Proxmox pages. |

Leave the development reload script, Playwright test code, Guacamole client,
CSS and server routing outside this conversion.

## Build and delivery

- Put a private npm project in top-level `panel-client/`. Keep the lockfile,
  configuration and `src/*.ts` there. Pin TypeScript as the only direct
  development dependency. Start with the tested 7.0.2 compiler. Use the local
  binary, with install scripts disabled and the platform package available.
- Ignore the client's `node_modules/` and exclude it from the
  [wheel source snapshot](../../scripts/check_wheel_artifact.py). Keep it outside
  the [setup copy roots](../../lib/setup_common.py), which reject symlinks.
- Emit committed UTF-8, LF-only JavaScript into
  `common/service_tools/panel_assets/`. Add `panel_assets/*.js` to the
  [service tools package data](../../pyproject.toml). The wheel snapshot
  excludes directories named `dist`. The [development watcher](../../scripts/panel_dev.py)
  already observes JavaScript under service tools.
- Use ES2022 for target and module, legacy module detection, the ES2022,
  DOM and DOM.Iterable libraries, an empty ambient types list, strict checking
  and no emit on error. Keep each runtime entry self-contained in a function
  invoked immediately. Use shared declaration files for types when useful.
  Avoid runtime imports, exports and cross-file globals. Check that the
  resulting scripts parse as classic scripts, including the combined response.
- Add `panel-build`, `panel-watch`, `panel-typecheck` and `panel-check` Make
  targets. The last should compile into an empty temporary directory and
  compare both names and bytes against tracked outputs. Fail on missing,
  stale, orphaned or untracked outputs. Leave the checkout untouched.
  Document the workflow in the [contributor checks](../agents/contributing/checks.md).
- Run the reproducibility check once in the existing Node 24 branch and
  release test jobs after Node setup. Keep npm installation explicit and
  separate from Python checks, wheel creation, panel startup and deployment.
  Exercise Node 26 compatibility when adopting or upgrading the toolchain.

## First change to land

1. Record current picker behavior in the existing
   [browser tests](../../tests/browser/status.spec.cjs). Cover keyboard choice,
   no matches, failed lookup, retry, manual entry and use from a destination
   form. Establish the initial script size and network request count.
2. Introduce the build and packaging rules above with one entry,
   `github-picker.ts`. Move its shared request cache, filtering, selection and
   event handlers together. Validate the response as unknown data, including
   each repository's name and private flag. Only reveal the enhanced controls
   after checking their element types. Keep manual entry available on failure.
3. Remove the corresponding JavaScript block from the Python string in the
   same change. Join the remaining program and compiled picker in a fixed
   order with an explicit statement boundary. Use a fixed list of packaged
   resources, read once at startup. Keep the [existing response and policy](../../common/service_tools/web_panel_service.py)
   and derive the integrity attribute and CSP hash from the exact served bytes.
4. Verify that one picker interaction has one effect, and that two pickers
   can share a request without sharing their input values. Check malformed
   responses and retry after a failed request. Qualify the built response in
   Chromium and Firefox with the real panel policy enabled.

## Subsequent changes

| Order | Move together | Acceptance |
| --- | --- | --- |
| 2 | Publishing polling, GitHub authorization, account cards, project filtering, release and build updates | Keep the polling helper with its callers. Preserve keyboard focus, copied-code feedback and open disclosures. Retain edits only on unchanged forms. Reset approvals on revision changes. Keep full game and demo BuildIDs separate. |
| 3 | Dashboard polling, status parsing, navigation, timestamps and route copying | Check each resource's response shape at runtime. Preserve cache validators, retry limits, pause, hidden-tab behavior and history restoration. Confirm each timer and listener has one owner. Remove the residual refresh string. |
| 4 | Proxmox address copy, then certificate installation, each independently | Verify clipboard success and fallback, platform choices, shell and browser presets, and the existing Node test harness. Hash the exact inline text, preserve the Proxmox-only policy and reject inline script closing tags in generated content. |

Keep each change independently reversible. Revert the source, generated files
and Python integration together. Avoid parallel implementations or a runtime
fallback to the compiler.

## Completion checks

- Verify clean rebuilds and deliberately exercise output drift and compiler
  failure. Confirm no partial build is accepted for release.
- Run the web suite, brand checks and relevant browser flows per change.
  Run the full panel browser suite and packaging checks before completion.
  Verify classic script parsing, matching hashes, unchanged script request
  count and no new external script origins. Review changes in response size.
- Exercise a source-staged install and an installed wheel outside the checkout
  with Node absent from the service path. Load the panel, retrieve the refresh
  script and render both inline variants. The package must work without
  TypeScript sources, a compiler, npm or a registry connection.
- Remove obsolete embedded programs, update contributor documentation and
  record qualified behavior and remaining gaps in the [coverage map](testing-coverage.md).

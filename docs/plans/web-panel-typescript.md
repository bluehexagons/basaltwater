# Web panel TypeScript conversion

The panel now uses strict TypeScript compiled directly by `tsc`. Generated
JavaScript ships in source deployments and wheels. The service needs only
its usual Python environment. See the [contributor workflow](../agents/contributing/checks.md#panel-typescript)
for installation, builds, watch mode and verification.

## Browser entry points

| Source | Responsibility |
| --- | --- |
| [dashboard.ts](../../panel-client/src/dashboard.ts) | Validate snapshots for the eight [status resources](../services/web-panel-status-reference.md), update existing cards, schedule bounded reads, and handle pause, visibility and history restoration. |
| [enhancements.ts](../../panel-client/src/enhancements.ts) | Dashboard navigation, local timestamps and route copying. |
| [publishing.ts](../../panel-client/src/publishing.ts) | Live account, GitHub authorization, build and release updates, project search, setup choices and bookmarks. Keep open disclosures and preserve edits only on unchanged forms. |
| [github-picker.ts](../../panel-client/src/github-picker.ts) | Share repository discovery across controls, validate results and support filtering, retry, keyboard selection and manual entry. |
| [certificates.ts](../../panel-client/src/certificates.ts) | Choose and copy a certificate installation script from server-rendered templates. |
| [proxmox.ts](../../panel-client/src/proxmox.ts) | Copy an inventory address or select it for manual copying. |

Python still renders the page, authorizes operations and validates submissions.
The existing manual controls work without JavaScript. The development reload
script, Playwright tests and third-party Guacamole client have separate lifecycles.

## Delivery contract

Each view declares its needs in [render_document](../../common/service_tools/web_panel_templates.py).
The default `client="static"` leaves out the shared script. Use `"enhance"`
for local timestamps and `"live"` for views with status regions or publishing
workflows. A sample data attribute in text never opts a page into scripting.
The [development tests](../../tests/test_web_panel_dev.py) check the requests
that should include the script.

The [refresh renderer](../../common/service_tools/web_panel_refresh.py) loads
the first four compiled scripts in the order above. Each runs in its own
function. The [resource loader](../../common/service_tools/web_panel_assets.py)
inserts explicit statement boundaries. The browser fetches one deferred
classic script at `/assets/panel-refresh.js`. The version query parameter,
integrity attribute and content security policy use the same SHA-256 digest.
The panel allows private immutable caching only for the current versioned URL.

The [certificate](../../common/service_tools/web_panel_ca_ui.py) and
[Proxmox](../../common/service_tools/web_panel_proxmox_views.py) renderers
embed the remaining scripts separately. Each hashes the exact inline text.
Only Proxmox pages receive the additional Proxmox script permission.

Keep source, compiled output and Python integration together when changing
or reverting behavior. The [private npm project](../../panel-client/package.json)
sits outside the [setup copy roots](../../lib/setup_common.py).
The [wheel check](../../scripts/check_wheel_artifact.py) skips installed npm
dependencies and requires all six compiled assets.

## Verification

`make panel-check` also exercises the compiled code with Node’s built-in
test runner. The checks cover snapshot shapes, retained data, unchanged
responses, legacy bookmarks and recovery after a polling failure. The browser
suite covers DOM integration and behavior with JavaScript disabled.

The conversion used TypeScript 7.0.2 on Node 24 and 26. Both produced the
same bytes. In a disposable checkout, the check rejected missing, extra,
untracked and stale outputs as well as a generated script containing an
inline closing tag. A deliberate type error failed compilation and left
previously generated files unchanged.

A staged source tree and an installed wheel loaded outside the checkout
without Node or npm on the service path. Both served the same script and
rendered both inline variants with matching hashes. The combined response
grew from 41,549 to 57,399 uncompressed bytes with the runtime checks and
compiler formatting. The [browser checks](../../tests/browser/status.spec.cjs)
verify the single request, response digest and policy together. The full
local browser suite passed all 182 cases on the converted panel, 91 each
in Chromium and Firefox, including the Guacamole integration.

See [panel coverage](testing-coverage-delivery-and-panels.md) for tested
flows and remaining limits.

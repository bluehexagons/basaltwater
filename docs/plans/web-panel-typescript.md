# Web panel TypeScript integration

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
| [web-reports.ts](../../panel-client/src/web-reports.ts) | Read local verification files, display failures and compare measured visits. |
| [proxmox.ts](../../panel-client/src/proxmox.ts) | Copy an inventory address or select it for manual copying. |

Python still renders the page, authorizes operations and validates submissions.
The existing manual controls work without JavaScript. The development reload
script, Playwright tests and third-party Guacamole client have separate lifecycles.

## Delivery contract

Each view declares its needs in [render_document](../../common/service_tools/web_panel_templates.py).
The default `client="static"` leaves out the shared script. Use `"enhance"`
for local timestamps and copying, `"reports"` for browser-local files,
`"live"` for status regions, and
`"publishing"` for publication workflows and GitHub device sign-in. A sample data attribute in text never opts a page into scripting.
The [development tests](../../tests/test_web_panel_dev.py) check the requests
that should include the script.

The [refresh renderer](../../common/service_tools/web_panel_refresh.py) adds dashboard
code only to live views and publishing and repository selection only to
publishing views. Both include the basic enhancements. Each entry point
runs in its own function. The [resource loader](../../common/service_tools/web_panel_assets.py)
inserts explicit statement boundaries. The browser fetches one deferred
classic script at `/assets/panel-refresh.js`. The version query parameter,
integrity attribute and content security policy use the same SHA-256 digest.
The panel allows private immutable caching only for the current versioned URLs.

The [certificate](../../common/service_tools/web_panel_ca_ui.py) and
[Proxmox](../../common/service_tools/web_panel_proxmox_views.py) renderers
embed the remaining scripts separately. Each hashes the exact inline text.
Only Proxmox pages receive the additional Proxmox script permission.

Keep source, compiled output and Python integration together when changing
or reverting behavior. The [private npm project](../../panel-client/package.json)
sits outside the [setup copy roots](../../lib/setup_common.py).
The [wheel check](../../scripts/check_wheel_artifact.py) skips installed npm
dependencies and requires every compiled asset.

## Verification

`make panel-check` also exercises the compiled code with Node’s built-in
test runner. The checks cover snapshot shapes, retained data, unchanged
responses, legacy bookmarks and recovery after a polling failure. The browser
suite covers DOM integration and behavior with JavaScript disabled.

See [panel coverage](testing-coverage-delivery-and-panels.md) for tested
flows and remaining limits.

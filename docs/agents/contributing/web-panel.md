# Web panel implementation map

Start in [common/service_tools](../../../common/service_tools/). The panel
renders HTML on the server. A view can opt into progressive enhancement.
Keep an ordinary link or a server-handled form for each core operation.

## Follow a request

1. Check page availability in [features](../../../common/service_tools/web_panel_features.py)
   and the route in [the service](../../../common/service_tools/web_panel_service.py).
   The `_PAGES` and `_ACTIONS` tables route ordinary GET pages and POST forms;
   public assets, status endpoints and special POST endpoints have separate paths.
   The service owns the HTTP boundary, including trusted proxy checks, request
   limits and CSRF validation. Hiding a link cannot authorize an action.
2. Find the POST handler for [publishing and Git credentials](../../../common/service_tools/web_panel_publishing_requests.py),
   [agents and admin cancellation](../../../common/service_tools/web_panel_agent_requests.py)
   or [shares and data](../../../common/service_tools/web_panel_data_requests.py).
   Preserve field allowlists, duplicate rejection and the relevant approval checks.
   Keep the operation and its persistent state in the owning service or library.
3. Render errors beside the affected form. Keep only safe, editable fields.
   Never echo secrets, command output or credentials. On success, redirect to
   a GET so a refresh cannot resubmit an operation.

## Change a screen

| Area | Where to start |
| --- | --- |
| Frame, navigation, feedback and controls | [Templates](../../../common/service_tools/web_panel_templates.py) and [base styles](../../../common/service_tools/web_panel_styles.py) |
| Host dashboard and local services | [Dashboard](../../../common/service_tools/web_panel_dashboard.py), [live regions](../../../common/service_tools/web_panel_refresh.py) and [status resources](../../../common/service_tools/web_panel_status.py) |
| Publishing | [View selection](../../../common/service_tools/web_panel_publishing.py), [navigation](../../../common/service_tools/web_panel_publishing_navigation.py), [layout](../../../common/service_tools/web_panel_publishing_layout.py), [form controls](../../../common/service_tools/web_panel_publishing_components.py) and [actions](../../../common/service_tools/web_panel_publishing_actions.py) |
| Agent tasks | [View selection](../../../common/service_tools/web_panel_agents.py), [editor](../../../common/service_tools/web_panel_agent_editor.py), [queue](../../../common/service_tools/web_panel_agent_tasks.py), [history](../../../common/service_tools/web_panel_agent_history.py) and [follow-ups](../../../common/service_tools/web_panel_agent_followups.py) |
| Secrets | [Routes and forms](../../../common/service_tools/privilege_approval_secrets.py), [styles, script and markup](../../../common/service_tools/privilege_secret_views.py) and the [broker calls](../../../common/service_tools/privilege_secrets.py). The [approval service](../../../common/service_tools/privilege_approval.py) serves these pages, not the panel |

Import components directly from their owners. Individual publishing views
can call `render_screen` without importing the top-level view selector.
The release workspace and rollout detail use the shared publishing
components for upload and itch.io status labels.

Use `inspect_t3code` from [T3 readiness](../../../lib/t3code_readiness.py)
for panel diagnostics. The CLI's explicit `doctor --fix` path calls
`repair_t3code`.

For shared pages, choose the [client mode](../../plans/web-panel-typescript.md#delivery-contract)
explicitly in `render_document`. Keep the six compiled scripts in sync using
the [TypeScript workflow](checks.md#panel-typescript).

## Verify the change

Run `make check-fast SUITE=web`, `make panel-check` and `make brand-check`.
The fast suite skips the static panel examples. If the brand check reports
stale examples, run `python3 scripts/export_brand.py`, review the generated
diff in `docs/brand` and commit it with the panel changes. Inspect the
[development gallery](../browser-testing.md#component-gallery) for shared
style changes. Run the [local browser suite](../browser-testing.md#run-the-local-suite)
for rendered behavior and the [VM check](../browser-testing.md#check-an-installed-panel-on-a-test-vm)
for a deployed HTTPS panel. Mock the manager the handler actually invokes.
For example, a publishing fixture and `state.publishing` can share a home
directory while remaining separate objects.

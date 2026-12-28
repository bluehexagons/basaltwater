"""Authenticated, browser-local inspection of release reports."""

from __future__ import annotations

from typing import Any

from common.service_tools.web_panel_templates import render_document, render_heading


_STYLE = """
.report-box { padding: clamp(14px,2vw,24px); background: var(--panel); border: 1px solid var(--line);
  border-radius: 12px; margin-top: 18px; }
.report-box p { margin: 6px 0; }
.report-box :is(.endpoint,small) { color: var(--muted); }
.report-tools, .report-heading { display: flex; flex-wrap: wrap; align-items: center;
  justify-content: space-between; gap: var(--control-gap); }
.report-tools { margin: 18px 0 10px; }
.report-tools label { position: relative; font-weight: 700; border-radius: var(--control-radius);
  color: var(--panel); background: var(--accent); padding: 10px 16px; min-height: var(--control-height); }
.report-tools label:focus-within { outline: var(--focus-ring); outline-offset: 3px; }
.report-tools input { position: absolute; inset: 0; opacity: 0; width: 100%; height: 100%; cursor: pointer; }
.report-box details { border-top: 1px solid var(--divider); padding-top: 4px; }
.report-box code { white-space: pre-wrap; overflow-wrap: anywhere; }
.report-box h3 { margin: 0; font-size: 1.08rem; }
.report-box ul { margin: 8px 0; padding-left: 20px; }
.report-box li + li { margin-top: 6px; }
.report-box .pass { color: var(--ok); }
.report-box .review { color: var(--warning); }
.report-box .fail { color: var(--bad); }
.report-box .readings { display: grid; gap: 12px; margin-top: 16px;
  grid-template-columns: repeat(auto-fit,minmax(min(100%,max(210px, calc(25% - 9px))),1fr)); }
.readings > div { background: var(--bg); border-radius: 8px; padding: 14px; }
.readings h4 { margin: 0 0 8px; text-transform: capitalize; }
.readings dl { display: grid; grid-template-columns: 1fr auto; font-size: .93rem; margin: 0; gap: 5px; }
.readings dd { margin: 0; text-align: right; font-variant-numeric: tabular-nums; }
.readings dd span { display: block; font-size: .9em; }
"""


def render_web_reports(state: Any, style: str) -> str:
    return render_document(
        title=f"Web reports · {state.manifest['host']}", style=style + _STYLE, client="reports",
        navigation=state.navigation("admin"),
        header="""<header class="dashboard-header"><div><p class="eyebrow">Release verification</p>
<h1>Web reports</h1><p class="lede">Review build output, delivery, browser checks and performance changes.</p></div>
<a class="refresh-link" href="/admin?view=activity">Admin activity</a></header>""",
        content=f"""<section class="report-box">
{render_heading("Open JSON reports", "diagnostics", heading_id="open-reports")}
<p id="report-help">Select up to eight files, each up to 1 MiB. Files stay in this tab.
Opening another set replaces these results.</p>
<noscript>Enable JavaScript to read local files, or inspect the JSON with the CLI.</noscript>
<div class="report-tools">
<label>Choose files<input type="file" id="report-files" multiple accept=".json,application/json" disabled
 autocomplete="off" aria-describedby="report-help"></label>
<button id="report-clear" type="button" class="account-secondary" disabled>Clear reports</button></div>
<p class="endpoint" role="status" id="report-status">No reports open</p>
<details><summary>How to capture reports</summary>
<p>Save CLI output outside Git. Use <code>--json</code> with <code>manifest ci</code>, <code>manifest check-output</code>,
<code>manifest rehearse</code> or <code>manifest check-site</code>.</p>
<p>Use a trusted preview and review browser actions before running a plan.</p>
<p><code>basaltw agent browser check-page URL --plan web-checks.json &gt; ~/checks.json</code></p>
<p>Measure the same scenario before and after a change. Set the limits for your site.</p>
<p><code>basaltw agent browser measure-page URL --build v1 &gt; ~/before.json</code></p>
<p><code>basaltw agent browser measure-page URL --build v2 --baseline ~/before.json --max-extra-bytes 1024 &gt; ~/after.json</code></p>
</details></section>
<div role="region" aria-label="Report results" id="report-results"></div>""",
        footer='<footer><a href="/">Back to dashboard</a><span>Reports are read locally</span></footer>',
    )

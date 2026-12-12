"""Development-only specimens built from production panel components."""

from __future__ import annotations

from common.service_tools.web_panel_styles import PAGE_STYLE
from common.service_tools.web_panel_templates import render_document, render_heading, render_notice

_STYLE = """
.samples { display: grid; gap: 20px; align-items: start; grid-template-columns: repeat(auto-fit, minmax(min(100%, 20rem), 1fr)); }
.samples section { min-width: 0; margin: 0; border: 1px solid var(--divider); border-radius: 12px;
  background: var(--panel); padding: clamp(12px, 2vw, 24px); }
.samples .status { margin: 12px 0; }
.samples label { display: block; margin-bottom: 16px; }
.samples .actions { display: flex; flex-wrap: wrap; gap: var(--control-gap); }
"""


def render_components(state) -> str:
    header = """<header><p class="eyebrow">Panel development</p><h1>Component gallery</h1>
<p class="lede">Try the controls, keyboard focus and system appearance. These examples never save changes.</p></header>"""
    content = f"""<div class="samples">
<section class="account-form">{render_heading("Form controls", "access")}
<label>Project name<input value="Alpine survey" autocomplete="off"></label>
<label>Destination<select><option>Testing</option><option>Production</option></select></label>
<label>Author email<input type="email" value="incomplete" aria-invalid="true" aria-describedby="sample-error"></label>
{render_notice("Enter an address such as author@example.test.", heading="Check the email address",
               failed=True, notice_id="sample-error", focus=False)}
</section>
<section>{render_heading("Actions", "maintenance")}
<div class="actions"><button type="button">Save changes</button><button type="button" class="account-secondary">Cancel</button>
<button type="button" class="publishing-button danger">Remove</button><button type="button" disabled>Unavailable</button></div>
<details><summary>Review a long reference</summary><code>sample-project/release-2026.10-dev-a78b282dd4d594292102fcfa265294a872958785</code></details>
</section>
<section>{render_heading("Feedback", "jobs")}
{render_notice("Changes saved.")}
<p class="empty">No builds yet.</p>
<p><span class="badge success">Ready</span> <span class="badge warning">Queued</span> <span class="badge error">Failed</span></p>
</section></div>"""
    return render_document(title="Component gallery", style=PAGE_STYLE + _STYLE, header=header, content=content,
                           navigation=state.navigation("dashboard"), footer='<footer><a href="/">Back to dashboard</a></footer>')

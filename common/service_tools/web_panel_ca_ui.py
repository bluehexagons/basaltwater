"""Progressive enhancement for the public CA enrollment instructions."""

from __future__ import annotations

from common.service_tools.web_panel_assets import integrity, script


PRESET_BUTTONS = '''<div class="trust-presets" data-trust-presets hidden aria-label="Common certificate setups">
<button type="button" data-trust-preset="arch:fish:chromium">CachyOS · Chrome</button>
<button type="button" data-trust-preset="arch:fish:firefox">CachyOS · Firefox</button>
<button type="button" data-trust-preset="windows:posix:system">Windows · Edge / Chrome</button>
<button type="button" data-trust-preset="macos:posix:system">macOS · Safari</button>
</div>'''


STYLE = """
.trust-presets { display: flex; flex-wrap: wrap; gap: 8px; }
.trust-presets button { min-height: 44px; white-space: normal; }
.trust-picker { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px;
  padding: 14px; margin: 16px 0; border: 1px solid var(--line); border-radius: 10px; }
.trust-picker label { min-width: 0; font-weight: 650; font-size: .85rem; }
.trust-picker small { display: block; margin-top: 6px; color: var(--muted); font-weight: 400; }
.trust-script-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; }
.trust-script-head h3 { margin: 0; font-size: 1rem; }
.trust-script-head button { min-height: 44px; }
.trust-script-output { display: block; width: 100%; height: 24rem; margin: 12px 0;
  padding: 14px; border: 1px solid var(--line); border-radius: 8px; resize: vertical;
  background: var(--bg); color: var(--text); font: .8rem/1.6 "DejaVu Sans Mono", monospace;
  white-space: pre; overflow: auto; }
.trust-script-output.trust-command { height: 7rem; white-space: pre-wrap; overflow-wrap: anywhere; }
.trust-copy-status { min-height: 1.5em; color: var(--muted); font-size: .85rem; margin: 0; }
.trust-next { padding: 12px 14px; border-left: 3px solid var(--sea); background: var(--sea-soft); }
[hidden] { display: none !important; }
@media (max-width: 650px) { .trust-picker { grid-template-columns: 1fr; gap: 12px; }
  .trust-script-head { align-items: stretch; flex-direction: column; }
  .trust-script-output { height: 22rem; }
  .trust-script-output.trust-command { height: 9rem; } }
""".strip()

SCRIPT = script("certificates.js")
SCRIPT_CSP = "'" + integrity(SCRIPT) + "'"

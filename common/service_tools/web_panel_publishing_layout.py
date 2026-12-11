"""Shared layout for publishing setup, archive selection and release review."""

from __future__ import annotations

from common.service_tools.web_panel_publishing import _escape, _status


STYLE = """
.publishing-flow { display:grid; gap:14px; min-width:0; }
.publishing .publishing-flow > *, .publishing-flow form > .publishing-card { margin-block:0; }
.publishing-flow .publishing-card > h2 { margin:0; font-size:1.12rem; }
.publishing-flow-actions, .publishing-flow-row-actions {
  display:flex; flex-wrap:wrap; align-items:center; gap:8px 14px;
}
.publishing-flow-actions { margin-top:14px; }
.publishing-flow > .publishing-flow-actions { margin-top:0; }
.publishing-flow-row-actions > form { margin:0; }
.publishing-flow-rows { list-style:none; margin:10px 0 0; padding:0; }
.publishing-flow-row {
  display:grid; grid-template-columns:minmax(0,1fr) minmax(0,auto); align-items:start;
  gap:6px 16px; padding:10px 0; border-top:1px solid var(--line);
}
.publishing-flow-row > * { min-width:0; }
.publishing-flow-row .publishing-muted { display:block; margin:2px 0 0; }
.publishing-flow-row > .publishing-status { justify-self:end; }
.publishing-flow-row-actions { grid-column:1/-1; }
.publishing-flow-row-actions > a { font-size:.875rem; display:inline-flex; align-items:center; min-height:32px; }
.publishing-flow-row-actions:has(> a:only-child) { grid-column:auto; justify-content:end; }
.publishing-flow-row-actions > a:focus-visible { outline-offset:3px; }
.publishing-flow .publishing-disclosure > summary { min-height:44px; align-content:center; cursor:pointer; }
.publishing-flow .publishing-card > .publishing-disclosure { margin-top:10px; }
.publishing-flow .publishing-approval > h2 { margin:0; font-size:1.12rem; }
.publishing-flow .publishing-approval > form { margin-bottom:0; }
@media (max-width: 620px) {
  .publishing-flow-row { grid-template-columns:minmax(0,1fr); }
  .publishing-flow-row > .publishing-status { justify-self:start; }
  .publishing-flow-row-actions > a { min-height:44px; }
  .publishing-flow-row-actions:has(> a:only-child) { justify-content:start; }
}
"""


def rows(items: str) -> str:
    return '<ul class="publishing-flow-rows">' + items + '</ul>' if items else ''


def destination_row(title: str, archive: str, *, note: str = "", status: str = "", tone: str = "neutral", actions: str = "") -> str:
    file = '<code class="publishing-muted">' + _escape(archive) + '</code>' if archive else ''
    hint = '<small class="publishing-muted">' + _escape(note) + '</small>' if note else ''
    tools = '<div class="publishing-flow-row-actions">' + actions + '</div>' if actions else ''
    return ('<li class="publishing-flow-row"><div><strong>' + _escape(title) + '</strong>' + file + hint + '</div>' +
            (_status(status, tone) if status else '') + tools + '</li>')

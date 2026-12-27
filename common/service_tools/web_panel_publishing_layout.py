"""Shared publishing document, controls layout and release review rows."""

from __future__ import annotations

from common.service_tools.web_panel_publishing_components import _escape, _status
from common.service_tools.web_panel_publishing_navigation import SCREENS, TOOL_SCREENS, href
from common.service_tools.web_panel_templates import render_document, render_icon


def render_screen(state, page_style: str, title: str, view: str, content: str, *, steam: bool = False) -> str:
    activity = ["activity", "build-jobs", "builds", "history", *(["releases"] if steam else []), "release-overview"]
    active = "activity" if view in activity else "tools" if view in TOOL_SCREENS or view == "tools" else (
        view if view in {"accounts", "runners"} else "projects")
    tabs = {"projects": "dashboard", "runners": "storage", "activity": "service-status", "accounts": "access", "tools": "admin"}
    primary = '<nav class="publishing-nav publishing-tabs" aria-label="Publishing screens">' + "".join(
        f'<a href="{_escape(href(tab))}"' + (' aria-current="page"' if tab == active else "") +
        f'>{render_icon(icon)}{SCREENS[tab]}</a>' for tab, icon in tabs.items()
    ) + '</nav>'
    navigation = ""
    if active == "activity" or view in TOOL_SCREENS:
        label, screens = ("Activity filters", activity) if active == "activity" else ("Publishing tools", TOOL_SCREENS)
        navigation += f'<nav class="publishing-nav" aria-label="{label}">' + "".join(
            f'<a href="{_escape(href(tab))}"' + (' aria-current="page"' if tab == view else "") +
            '>' + ("Project releases" if tab == "activity" else SCREENS[tab]) + '</a>' for tab in screens
        ) + '</nav>'
    return render_document(client="publishing", title=title + " · Publishing", style=page_style + _PAGE_STYLE, navigation=state.navigation("publishing"),
                           header='<header class="publishing-header"><div><p class="eyebrow">Publishing</p><h1>' +
                                  _escape(title) + '</h1></div>' + primary + '</header>',
                           content='<div class="publishing publishing-screen" data-publishing-screen>' + navigation + content + '</div>',
                           footer="")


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
.publishing-flow-row-actions:has(> a:only-child) { grid-column:2; justify-content:end; }
.publishing-flow-row-actions > a:focus-visible { outline-offset:3px; }
.publishing-flow .publishing-disclosure > summary { min-height:44px; align-content:center; cursor:pointer; }
.publishing-flow .publishing-card > .publishing-disclosure { margin-top:10px; }
.publishing-flow .publishing-card > .publishing-disclosure:only-child { margin-block:-10px; }
.publishing-flow .publishing-approval > h2 { margin:0; font-size:1.12rem; }
.publishing-flow .publishing-approval > form { margin-bottom:0; }
@media (max-width: 620px) {
  .publishing-flow-row { grid-template-columns:minmax(0,1fr); }
  .publishing-flow-row > .publishing-status { justify-self:start; }
  .publishing-flow-row-actions > a { min-height:44px; }
  .publishing-flow-row-actions:has(> a:only-child) { grid-column:1; justify-content:start; }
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


_PAGE_STYLE = '''
.publishing-journey {
  display:grid; grid-auto-flow:column; grid-auto-columns:minmax(0,1fr); gap:10px;
  margin:12px 0; padding:0; counter-reset:stage; list-style:none;
}
.publishing-journey li {
  display:grid; grid-template-columns:auto 1fr; align-items:center; gap:2px 10px;
  padding:12px; border-radius:8px; background:var(--bg); color:var(--muted);
}
.publishing-journey li::before {
  counter-increment:stage; content:counter(stage); display:grid; place-items:center;
  width:1.7em; height:1.7em; border-radius:50%; background:var(--accent-soft); color:var(--accent); font-weight:700;
}
.publishing-journey strong { color:var(--text); }
.publishing-journey span { grid-column:2; font-size:.9rem; }
.publishing-journey [aria-current] { background:var(--workspace-soft); }
.publishing-journey [aria-current]::before { background:var(--workspace); color:var(--bg); }
@media(max-width:42rem) {
  .publishing-journey:has(span) { grid-auto-flow:row; }
  .publishing-journey:not(:has(span)) li { display:flex; flex-direction:column; padding:8px 2px; font-size:.85rem; }
}

.publishing { --publishing-padding: clamp(14px, 2vw, 22px); }
.publishing-header, .publishing-screen { max-width:72rem; margin-inline:auto; overflow-wrap:anywhere; }
.publishing-header {
  display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:16px 24px;
  padding:20px 22px; margin-bottom:22px;
}
.publishing-header > div { min-width:0; flex:1 0 min(100%,14rem); }
.publishing h2, .publishing h3 { letter-spacing:-.02em; line-height:1.3; }
.publishing :is(button, .publishing-button) { font-size:.92rem; justify-content:center; text-align:center; }
.publishing :is(a, button, summary, input, select, textarea):focus-visible, .publishing-tabs a:focus-visible {
  outline:3px solid var(--accent); outline-offset:2px;
}
.publishing a { color: var(--accent); text-underline-offset: .18em; }
.publishing-versions { margin:0; list-style:none; padding:0; }
.publishing-versions li { border-top:1px solid var(--divider); padding:10px 0; overflow-wrap:anywhere; }
.publishing-track-grid .publishing-card { margin:0; }
.publishing-track-grid .publishing-versions { margin-top:12px; }
.publishing-track-grid .publishing-versions li { font-size:.92rem; }
.publishing-track-grid .publishing-track { background:var(--panel); border-color:var(--divider); }
.publishing-versions li > div { margin-top:4px; }
.publishing-versions li:last-child { padding-bottom:0; }
.publishing-nav, .publishing-activity, .publishing-links, .publishing-actions {
  display: flex; flex-wrap: wrap; align-items: center; gap: 4px 14px;
}
.publishing-nav {
  gap: 4px; padding-bottom: 4px; border-bottom: 1px solid var(--divider);
}
.publishing-nav a, .publishing-activity a {
  display: inline-flex; align-items: center; min-height: 44px; padding: 6px 10px;
  border-radius: 6px; font-weight: 650;
}
.publishing-nav a { text-decoration:none; gap:7px; color:var(--muted); }
.publishing-nav a:hover { background:var(--accent-soft); color:var(--accent); }
.publishing-nav a[aria-current="page"] { color:var(--workspace); background:var(--workspace-soft); box-shadow:inset 0 -2px var(--workspace); }
.publishing-tabs {
  padding:4px; border:1px solid var(--divider); border-radius:10px; background:var(--panel); font-size:.875rem;
}
.publishing-tabs a { padding:8px 12px; }
.publishing-tabs svg { flex:none; width:18px; height:18px; }
.publishing-tabs a[aria-current] { box-shadow:none; }
.publishing-links a, .publishing-breadcrumb a, .publishing-github-picker a {
  display:inline-flex; align-items:center; min-height:44px; max-width:100%;
}
.publishing-screen :is(label, .publishing-form, .publishing-card, .publishing-flow) { min-width:0; }
.publishing-screen .publishing-card { border-color:var(--divider); }
.publishing-screen .publishing-disclosure { border-color:var(--divider); }
.publishing-screen .publishing-disclosure > summary { min-height:44px; align-content:center; }
.publishing-screen .publishing-form :is(input:not([type=checkbox]),textarea,select) { min-width:0; font-weight:400; }
.publishing-screen .publishing-form select { width:100%; }
.publishing-fields > label:not(.publishing-checkbox) { align-self:end; }
.publishing-screen .publishing-form .publishing-actions { gap:10px; }
.publishing-screen .publishing-github-picker { grid-template-columns:minmax(0,1fr); padding:12px; background:var(--bg); border-radius:8px; }
.publishing-github-picker select[size] { padding:4px; background-image:none; }
.publishing-github-picker option { padding:5px 6px; }
.publishing-github-picker [data-github-results-status] { color:var(--muted); font-size:.9rem; }
.publishing-github-picker [data-github-results-status][data-error] { color:var(--bad); }
.publishing-github-picker :is(label,select)[hidden] { display:none; }
.publishing-github-picker button[hidden] { display:none; }
.publishing-screen [role=alert]:focus { outline:3px solid var(--accent); outline-offset:2px; }
@media(max-width:46rem) {
  .publishing-header { padding:14px 12px 8px; gap:12px; }
  .publishing-header .publishing-tabs { width:calc(100% + 12px); margin-inline:-6px; flex:none; gap:0; padding:2px; }
  .publishing-tabs a { flex:1 1 auto; justify-content:center; flex-direction:column; gap:4px; padding:7px 2px; font-size:clamp(.69rem,3.2vw,.85rem); }
}
@media(max-width:35rem) {
  .publishing-nav { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); font-size:.875rem; }
  .publishing-screen .publishing-nav a { padding:5px 7px; }
  .publishing-tabs { display:flex; }
  .publishing-screen .publishing-github-picker { padding:10px; }
}
.publishing-screen > .publishing-nav { margin-bottom: 14px; }
.publishing-nav:not(.publishing-tabs) a { font-size:.9em; font-weight:550; }
.publishing-screen > .publishing-section { margin-top:14px; }
.publishing-screen-intro, .publishing-list-row {
  display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 6px 16px;
}
.publishing-screen-intro { margin-bottom: 12px; }
.publishing-breadcrumb { margin: 0; color: var(--muted); }
.publishing-list-row { padding: 14px 16px; border-bottom: 1px solid var(--line); }
.publishing-list-row > div, .publishing-management { min-width:0; overflow-wrap:anywhere; }
.publishing-list-row h2, .publishing-list-row h3 { margin: 0; font-size: 1.08rem; }
.publishing-list-row p { margin: 4px 0 0; color: var(--muted); }
.publishing-screen-card h2 { margin: 0; font-size: 1.12rem; }
.publishing-tool-grid { display: grid; grid-template-columns: repeat(auto-fit,minmax(min(100%,16rem),1fr)); gap: 12px; }
.publishing-tool-grid .publishing-card { margin: 0; padding-top:8px; }
.publishing-tool-grid h2 a { display:flex; align-items:center; min-height:44px; gap:12px; justify-content:space-between; }
.publishing-tool-grid h2 a::after { content:""; width:8px; height:8px; flex:none; transform:rotate(45deg);
  border:solid currentColor; border-width:2px 2px 0 0; }
.publishing-tool-grid p { margin:0; color:var(--muted); }
.publishing-focus-heading {
  display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap;
  margin: 0; padding: 12px var(--publishing-padding); font-size: 1.1rem;
}
a.publishing-button { min-height: var(--control-height); max-width: 100%; display: inline-flex; align-items: center; padding: 8px 12px; border-radius: var(--control-radius); text-decoration: none; font-weight: 700; }
.publishing a.publishing-button.primary { color: var(--bg); background: var(--accent); }
.publishing a.publishing-button:hover { text-decoration: underline; }
.publishing-activity { list-style: none; padding: 0; margin: 12px 0 0; }
.publishing-activity a { background: var(--accent-soft); }
.publishing-section { margin-top: 30px; }
.publishing-section > h2 { margin-bottom: 12px; }
.publishing-section > p:not(.empty) { color: var(--muted); margin: 0 0 12px; }
.publishing [id] { scroll-margin-block-start: 18px; }
.publishing-card {
  min-width: 0; padding: var(--publishing-padding); margin: 10px 0;
  background: var(--panel); border: 1px solid var(--line); border-radius: 10px;
}
.publishing-card:is(:target, :has(> :target)) { outline: 2px solid var(--accent); outline-offset: 2px; }
.publishing-section:target > h2 { color: var(--accent); }
.publishing-card h3, .publishing-card h4 { margin: 0; }
.publishing-card p { margin: 8px 0; }
.publishing-card > :last-child, .publishing-record-content > :last-child { margin-bottom: 0; }
.publishing-grid, .publishing-comparison {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 280px), 1fr)); gap: 12px;
}
.publishing-grid > .publishing-card { margin: 0; }
.publishing-project-actions { display: flex; flex-wrap: wrap; gap: 8px; margin: 12px 0; }
.publishing-project-actions .publishing-form { margin: 0; }
.publishing-project-progress:not(:empty) { margin: 10px 0; }
.publishing-project-progress a {
  display: inline-flex; align-items: center; min-height: 44px; max-width: 100%;
  padding: 8px 12px; border-radius: 6px; background: var(--accent-soft);
  font-weight: 650; overflow-wrap: anywhere;
}
.publishing-session, .publishing-approval {
  padding: var(--publishing-padding); border: 1px solid var(--line); border-radius: 8px; background: var(--bg);
}
.publishing-session, .publishing-approval { border-inline-start: 3px solid var(--accent); }
.publishing-approval { background: color-mix(in srgb, var(--accent-soft) 45%, var(--panel)); }
.publishing-browser-play { margin-block: 12px; overflow-wrap: anywhere; }
.publishing-browser-play h3 { margin: 0; font-size: 1.1rem; }
.publishing-browser-play ol { padding-inline-start: 1.5em; }
.publishing-browser-play li + li { margin-top: 8px; }
.publishing-browser-play li::marker { color: var(--accent); font-weight: 700; }
.publishing-browser-play p:last-child { margin-bottom: 0; }
.publishing-heading, .publishing-subheading {
  display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 6px 16px;
}
.publishing-section .publishing-card h2, .publishing-heading h2 { margin:0; font-size:1.12rem; }
.publishing-subheading h3 { margin: 4px 0; font-size: 1rem; }
.publishing-destination { font: .9rem "DejaVu Sans Mono", monospace; }
.publishing-muted, .publishing-record > span, .publishing-record-status time { color: var(--muted); }
.publishing-muted, .publishing-activity, .publishing-record > span, .publishing-record-status time { font-size: .85rem; }
.publishing-error { color: var(--bad); }
.publishing-error:empty { margin: 0; }
.publishing-status {
  --status-ink: var(--muted);
  display:inline-block; padding: 4px 9px; border-radius: 6px; color: var(--status-ink);
  background: color-mix(in srgb, var(--status-ink) 10%, var(--panel));
  font-size: .8rem; font-weight: 650;
}
.publishing-status.active { --status-ink: var(--accent); }
.publishing-status.attention { --status-ink: var(--warning); }
.publishing-status.error { --status-ink: var(--bad); }
.publishing-status.success { --status-ink: var(--ok); }
.publishing-preparations {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 245px), 1fr)); gap: 8px;
  list-style: none; padding: 0; margin: 8px 0 16px;
}
.publishing-preparations li { padding: 10px 12px; border: 1px solid var(--line); border-radius: 8px; background: var(--panel); }
.publishing-preparations li:target { outline: 2px solid var(--accent); outline-offset: 2px; }
.publishing-preparations p { margin: 4px 0; }
[data-build-job-list] { display: grid; gap: 12px; }
[data-build-job-list] article { min-width: 0; overflow-wrap: anywhere; margin:0; }
[data-build-job-list] .publishing-preparations { display:block; margin-bottom:0; }
[data-build-job-list] .publishing-preparations li { border:0; border-top:1px solid var(--divider); border-radius:0; padding:0; }
[data-build-job-list] .publishing-preparations a, .publishing-build-reading {
  display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:8px 12px; padding:12px 0;
  text-decoration:none;
}
[data-build-job-list] .publishing-preparations a:hover strong { text-decoration:underline; }
[data-build-job-list] .publishing-record-status { display:flex; flex-wrap:wrap; align-items:center; gap:12px; }
.runner-workspace { display:grid; gap:14px; grid-template-columns:minmax(0,1fr); }
.runner-columns { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,27rem),1fr)); gap:14px; align-items:start; }
.runner-columns :target { outline:2px solid var(--workspace); outline-offset:2px; }
.runner-workspace :is(h2, .publishing-card, .runner-row form) { margin:0; }
.runner-workspace h2 { font-size:1.12rem; }
.runner-workspace .runner-dispatch { border-inline-start:4px solid var(--workspace); }
.runner-row { display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:8px 18px; }
.runner-row > div { min-width:0; }
.runner-row .publishing-form { max-width:100%; }
.runner-row .publishing-status { margin-inline-start:6px; }
.runner-row small { display:block; margin-top:4px; color:var(--muted); font-size:.875rem; }
.runner-list { list-style:none; margin:12px 0 0; padding:0; }
.runner-list li { padding:14px 0; border-top:1px solid var(--divider); }
.runner-list li:last-child { padding-bottom:0; }
.runner-list .publishing-disclosure { border:0; font-size:.875rem; }
.runner-workspace .publishing-card > .publishing-disclosure { margin-top:14px; }
.runner-workspace h3 { margin-top:14px; font-size:1rem; }
.runner-workspace .publishing-form > label { flex-basis:14rem; }
@media(max-width:35rem) {
  .runner-workspace .publishing-form:not(.runner-row form) > button { width:100%; }
}
[data-build-job-list] .publishing-preparations a:focus-visible { outline-offset: 4px; }
.publishing-record-card { padding: 0; }
.publishing-summary {
  width: 100%; display: grid; grid-template-columns: 12px minmax(0, 1fr) minmax(0, 42%);
  align-items: center; gap: 4px 12px; padding: 12px var(--publishing-padding);
  border-radius: 9px; color: var(--text); list-style: none;
}
.publishing-summary::-webkit-details-marker { display: none; }
.publishing-summary::before {
  content: ""; width: 7px; height: 7px; margin-left: 1px; color: var(--accent);
  border: solid currentColor; border-width: 0 2px 2px 0; transform: rotate(-45deg);
}
.publishing-record-card[open] > .publishing-summary::before { transform: translateY(-2px) rotate(45deg); }
.publishing-summary:hover, .publishing-record-card[open] > .publishing-summary { background: var(--accent-soft); }
.publishing-record { display: grid; gap: 2px; min-width: 0; }
.publishing-record-status { display: grid; justify-items: end; gap: 4px; text-align: end; }
.publishing-record-content { padding: var(--publishing-padding); border-top: 1px solid var(--line); }
.publishing-facts {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 190px), 1fr)); gap: 8px 16px;
  padding: 10px 12px; margin: 0 0 12px; border-radius: 8px; background: var(--bg);
}
.publishing-facts dt { color: var(--muted); font-size: .82rem; }
.publishing-facts dd { margin: 2px 0 0; }
.publishing-disclosure { margin-top: 4px; border-top: 1px solid var(--line); }
.publishing-disclosure > summary { font-weight: 650; }
.publishing-disclosure > summary:hover { text-decoration: underline; }
.publishing-card > .publishing-disclosure:first-child { border-top: 0; margin-top: -5px; }
.publishing-older { padding-inline: 4px; }
.publishing-block { margin-bottom: 12px; padding-bottom: 8px; }
.publishing-form {
  display: flex; flex-wrap: wrap; align-items: end; gap: var(--control-gap); margin: 12px 0 16px;
}
.publishing-form > label { flex: 1 1 210px; }
.publishing-form > .publishing-wide, .publishing-form > .publishing-checkbox { flex: 1 1 100%; }
.publishing-github-repository { grid-column:1/-1; min-width:0; }
.publishing-github-repository > label { display:grid; gap:4px; }
.publishing-github-picker { display:grid; gap:8px; margin-top:10px; }
.publishing-github-picker label { display:grid; gap:4px; }
.publishing-github-picker select { max-width:100%; }
.publishing-github-picker [data-github-results-status] { margin:0; }
.publishing-form small { display: block; color: var(--muted); font-weight: 400; }
.publishing-form textarea { resize: vertical; }
.publishing-fields {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 210px), 1fr)); gap: 10px;
  flex: 1 1 100%; min-width: 0; padding: 10px 12px 12px; margin: 0;
  border: 1px solid var(--line); border-radius: 8px;
}
.publishing-fields legend { padding: 0 4px; font-weight: 650; }
.publishing-form:is([action="/actions/publishing/project"], [action="/actions/publishing/track-testing"], [action="/actions/publishing/track-itch"]) .publishing-fields {
  grid-template-columns:repeat(auto-fit,minmax(min(100%,21rem),1fr)); gap:12px 18px; padding:12px 16px 16px;
  border-color:var(--divider);
}
.publishing-form[action="/actions/publishing/project"] > .publishing-disclosure { flex:1 1 100%; min-width:0; }
.publishing-fields > .publishing-disclosure { grid-column:1/-1; min-width:0; }
.publishing-fields > .publishing-disclosure > label { display:grid; gap:4px; }
.publishing-management { display:flex; align-items:start; flex-wrap:wrap; gap:10px 24px; }
.publishing-management > :is(form,details) { margin:0; border:0; }
.publishing-management summary { color:var(--bad); }
.publishing-management details[open] { flex-basis:100%; }
.publishing-grid > div { min-width:0; overflow-wrap:anywhere; }
.publishing-source-hint { flex-basis:100%; margin:6px 0 0; }
.publishing-fields > :is(.publishing-wide,.publishing-options) { grid-column:1/-1; }
.publishing-options { display:grid; grid-template-columns:subgrid; align-items:center; }
.publishing-fields .publishing-wide textarea { font-family:monospace; }
.publishing-fields > .publishing-field-help { grid-column: 1 / -1; }
.publishing-checkbox { display: flex; align-items: center; min-height: 44px; gap: 9px; }
.publishing-checkbox input { flex: none; width: 18px; height: 18px; margin: 0; accent-color: var(--accent); }
.publishing-comparison pre { max-height: 32rem; overflow-wrap: anywhere; margin-top: 6px; font-size: .875rem; }
@media (max-width: 700px) {
  .publishing-summary { grid-template-columns: 12px minmax(0, 1fr); }
  .publishing-record-status { grid-column: 2; display: flex; align-items: center; flex-wrap: wrap; gap: 4px 8px; text-align: start; }
}
'''

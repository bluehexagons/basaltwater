"""Base typography, layout and responsive rules shared across panel views."""

from __future__ import annotations


PAGE_STYLE = """
:root {
  --control-height: 44px;
  --control-radius: 8px;
  --control-gap: 12px;
  --focus-ring: 3px solid var(--accent);
}
* { box-sizing: border-box; }
body {
  margin: 0;
  background: var(--bg);
  color: var(--text);
  font: 15px/1.5 system-ui, sans-serif;
}
main { max-width: 1560px; margin: 0 auto 0 248px; padding: 24px 28px 48px; }
body { overflow-wrap: anywhere; }
.sidebar {
  position: fixed; inset: 0 auto 0 0; width: 248px; padding: 20px 14px;
  background: var(--panel); border-right: 1px solid var(--divider); overflow-y: auto;
}
.sidebar a { display: flex; align-items: center; gap: 11px; min-height: 44px; padding: 10px 12px;
  margin: 1px 0; color: var(--muted); text-decoration: none; border-radius: 8px; font-size: .86rem; }
.sidebar a svg { flex: none; }
.nav-group { margin: 16px 12px 6px; color: var(--muted); font-size: .69rem; font-weight: 750;
  letter-spacing: .12em; text-transform: uppercase; }
.nav-group:not(:first-child) { padding-top: 16px; border-top: 1px solid var(--divider); }
.sidebar a:hover { background: var(--accent-soft); color: var(--accent); }
a { color: var(--accent); text-underline-offset: .2em; }
a:hover { text-decoration-thickness: 2px; }
:is(a, button, summary, input, select, textarea):focus-visible, .status:focus {
  outline: var(--focus-ring); outline-offset: 3px;
}
h2, h3, #trust, #dashboard-sections { scroll-margin-top: 18px; }
h2:target, h3:target, #trust:target h2 { color: var(--section-ink); }
.refresh-link { color: var(--accent); display: inline-block; padding: 10px 0; text-underline-offset: 4px; }
header .refresh-link { padding: 10px 14px; margin-top: 18px; min-height: 44px; border: 1px solid var(--accent);
  border-radius: 8px; text-decoration: none; font-size: .83rem; font-weight: 650; }
header .refresh-link:not(.agent-primary) { background: var(--panel); }
header .refresh-link:not(.agent-primary):hover { background: var(--accent-soft); }
.metric-value.active { color: var(--ok); }
.metric-value.failed, .metric-value.unavailable { color: var(--bad); }
.panel-drawers { display: grid; gap: 10px; margin-top: 14px; }
.panel-drawer {
  margin: 0;
  border: 1px solid var(--line);
  border-radius: 10px;
  background: var(--panel);
  overflow: hidden;
}
.panel-drawer > summary {
  display: flex;
  width: 100%;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  padding: 12px 16px;
  color: var(--text);
  font-weight: 650;
  list-style: none;
}
.panel-drawer > summary::-webkit-details-marker { display: none; }
.panel-drawer > summary:hover { background: var(--accent-soft); }
.panel-drawer > summary::after {
  content: "Show +";
  flex: none;
  padding: 3px 10px;
  border-radius: 999px;
  background: var(--accent-soft);
  color: var(--accent);
  font-size: .78rem;
  font-weight: 700;
}
.panel-drawer[open] > summary {
  border-bottom: 1px solid var(--divider);
  background: var(--panel);
}
.panel-drawer[open] > summary::after { content: "Hide −"; }
.panel-drawer-body {
  padding: 14px 16px;
  background: var(--bg);
}
.panel-drawer-body > :first-child { margin-top: 0; }
.panel-drawer-body > :last-child { margin-bottom: 0; }
.disclosure-more {
  margin-top: 10px;
}
.disclosure-more > summary {
  display: flex;
  width: 100%;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 10px 16px;
  border: 1px dashed var(--line);
  border-radius: 10px;
  background: var(--panel);
  color: var(--accent);
  font-weight: 650;
  list-style: none;
}
.disclosure-more > summary::-webkit-details-marker { display: none; }
.disclosure-more > summary:hover { border-color: var(--accent); background: var(--accent-soft); }
.disclosure-more > summary::after {
  content: "+";
  font-size: 1.1rem;
  line-height: 1;
}
.disclosure-more[open] > summary {
  margin-bottom: 10px;
  border-style: solid;
}
.disclosure-more[open] > summary::after { content: "−"; }
.history > summary { margin: 10px 0; }
.panel-drawer.history > summary { margin: 0; }
.diagnostic-filters {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 180px), 1fr));
  gap: 14px; align-items: end; padding: 18px; margin-bottom: 18px;
  background: var(--panel); border: 1px solid var(--divider); border-radius: 12px;
}
.diagnostic-filters label { min-width: 0; font-weight: 650; }
.diagnostic-filters > div { min-width: 0; }
select, .diagnostic-filters input, .account-form input,
.publishing-form :is(input:not([type="checkbox"], [type="hidden"], [type="radio"]), textarea) {
  display: block; width: 100%; min-width: 0; min-height: var(--control-height);
  margin-top: 6px; padding: 8px 10px; font: inherit; font-size: 1rem; font-weight: 400;
  background: var(--panel); color: var(--text); border: 1px solid var(--line); border-radius: var(--control-radius);
}
:is(.account-form, .publishing-form) [aria-invalid=true] { border-color: var(--bad); border-inline-start-width: 4px; }
:is(.account-form, .publishing-form) label { min-width: 0; font-weight: 650; }
.sidebar a[aria-current="page"] { background: var(--accent-soft); color: var(--accent);
  box-shadow: inset 3px 0 var(--accent); font-weight: 700; }
.metric a { display: inline-block; min-height: 44px; padding-top: 10px; color: var(--accent); font-size: .85rem; }
.job-facts { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 220px), 1fr)); gap: 16px; }
.job-facts dt { color: var(--muted); font-size: .85rem; }
.job-facts dd { margin: 4px 0 0; }
.job-load { margin-bottom: 14px; }
.badge.success { color: var(--ok); }
header { margin-bottom: 18px; padding: 20px 22px; border: 1px solid var(--divider); border-radius: 12px; }
.dashboard-header { display: flex; align-items: center; justify-content: space-between; gap: 12px 20px; }
.dashboard-header > div { min-width: 0; }
.dashboard-header .meta { margin-top: 12px; }
.dashboard-header .meta div { padding: 0; border-radius: 0; background: none; }
.dashboard-header .meta div + div { border-left: 1px solid var(--line); padding-left: 12px; }
.dashboard-header .refresh-link { margin: 0; flex: none; max-width: 100%; }
.dashboard-header .data-header-links { justify-content: end; gap: 8px; }
.eyebrow {
  margin: 0 0 6px;
  color: var(--accent);
  font-size: .75rem;
  font-weight: 750;
  letter-spacing: .11em;
  text-transform: uppercase;
}
h1 {
  margin: 0;
  font-size: clamp(1.55rem, 3vw, 2rem);
  letter-spacing: -.035em;
  line-height: 1.16;
}
.lede { max-width: 65ch; margin: 6px 0 0; color: var(--muted); font-size: .9rem; }
.meta {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin: 22px 0 0;
}
.meta div {
  display: flex;
  gap: 7px;
  padding: 7px 10px;
  border-radius: 6px;
  background: var(--bg);
  font-size: .8rem;
}
.meta dt { color: var(--muted); }
.meta dd { margin: 0; font-weight: 650; }
section { margin-top: 20px; }
.section-heading {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  margin-bottom: 10px;
}
h2 { margin: 0; font-size: 1.2rem; letter-spacing: -.015em; }
.count { color: var(--muted); font-size: .8rem; }
.catalog-nav { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 18px;
  margin: 14px 0 0; color: var(--muted); font-size: .85rem; }
.catalog-nav a { display: inline-flex; align-items: center; min-height: 44px; color: var(--accent); text-underline-offset: 4px; }
#dashboard-sections { margin: -6px 0 22px; border-bottom: 1px solid var(--divider); }
#dashboard-sections > span { font-size: .72rem; font-weight: 700; text-transform: uppercase; letter-spacing: .06em; }
#dashboard-links { display: flex; flex-wrap: wrap; gap: 0 18px; }
#dashboard-links a { text-decoration: none; font-weight: 600; font-size: .8rem; }
#dashboard-links a:hover { text-decoration: underline; }
#dashboard-sections button { display: none; }
@media (max-width: 700px) {
  #dashboard-sections:has(button[aria-expanded]) > span { display: none; }
  #dashboard-sections button[aria-expanded] { display: flex; justify-content: space-between; gap: 8px;
    width: 100%; background: transparent; color: var(--accent); padding: 10px 0; }
  #dashboard-sections button[aria-expanded]::after { content: "+"; }
  #dashboard-sections button[aria-expanded=true]::after { content: "−"; }
  #dashboard-sections button[aria-expanded=false] + #dashboard-links { display: none; }
  #dashboard-links { width: 100%; display: grid; grid-template-columns: repeat(auto-fit,minmax(min(100%,9rem),1fr)); }
}
.action-list { list-style: none; margin: 0; padding: 0; border: 1px solid var(--line);
  border-radius: 10px; background: var(--panel); }
.action-row { display: grid; grid-template-columns: 34px minmax(0, 1fr) auto;
  align-items: center; gap: 8px 14px; padding: 10px 14px; border-bottom: 1px solid var(--line); }
.action-row:first-child { border-top-left-radius: 9px; border-top-right-radius: 9px; }
.action-row:last-child { border-bottom: 0; border-bottom-left-radius: 9px; border-bottom-right-radius: 9px; }
.action-copy { min-width: 0; }
.action-copy h3 { margin: 0; font-size: .9rem; }
.action-copy p { margin: 3px 0 0; color: var(--muted); font-size: .82rem; }
.action-meta { display: grid; gap: 2px; color: var(--muted); font-size: .75rem; }
.action-meta strong { color: var(--section-ink); font-weight: 650; }
.tool-row { grid-template-columns: 34px minmax(0, 1fr) 200px auto; }
.row-action { display: inline-flex; align-items: center; gap: 6px; min-height: 44px; font-size: .85rem; white-space: nowrap; }
.action-unavailable { max-width: 220px; margin: 0; color: var(--warning); font-size: .82rem; }
@media (max-width: 1150px) {
  .tool-row { grid-template-columns: 34px minmax(0, 1fr) auto; }
  .tool-row .action-meta { grid-column: 2; display: flex; flex-wrap: wrap; gap: 2px 12px; }
  .tool-row .row-action { grid-column: 3; grid-row: 1 / 3; }
}
@media (max-width: 650px) {
  .action-row, .tool-row { grid-template-columns: 34px minmax(0, 1fr); gap: 6px 10px; padding: 10px 12px; }
  .action-icon { align-self: start; }
  .action-row .row-action, .action-row .action-unavailable { grid-column: 2; grid-row: auto; justify-self: start; }
  .action-unavailable { max-width: none; }
}
.grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 230px), 1fr));
  gap: 10px;
}
.service-grid { grid-template-columns: repeat(auto-fit, minmax(min(100%, 360px), 1fr)); }
.card {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 10px 12px;
  border: 1px solid var(--accent-soft);
  border-radius: 12px;
  background: var(--panel);
  box-shadow: var(--shadow);
  color: var(--text);
  text-decoration: none;
}
a.card:hover { border-color: var(--accent); background: linear-gradient(var(--accent-soft), var(--panel)); }
.card strong { font-size: .9rem; letter-spacing: -.02em; }
.card-top { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.service-title { display: flex; flex: 1; min-width: 0; flex-direction: column; }
.service-kind { color: var(--muted); font-size: .72rem; }
.service-detail { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 12px; }
.service-arrow { color: var(--accent); font-size: 1.2rem; }
.card-description { color: var(--muted); font-size: .8rem; }
.card-status { display: flex; align-items: center; gap: 6px; font-size: .75rem; font-weight: 700; }
.card-status::before { content: ""; width: 6px; height: 6px; border-radius: 50%; background: currentColor; flex: none; }
.card-status.ready { color: var(--ok); }
.card-status.attention { color: var(--warning); }
.card-status.unavailable { color: var(--bad); }
.card-url {
  margin-top: auto;
  padding-top: 6px;
  border-top: 1px solid var(--accent-soft);
  color: var(--muted);
  font-size: .72rem;
  overflow-wrap: anywhere;
}
.overview-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 170px), 1fr));
  gap: 10px;
  margin: 0;
}
.metric {
  min-height: 92px;
  padding: 10px 12px;
  border: 1px solid var(--accent-soft);
  border-radius: 12px;
  background: var(--panel);
  box-shadow: var(--shadow);
}
.metric dt { color: var(--muted); font-size: .82rem; }
.metric dd { margin: 3px 0 0; }
.metric-value { display: block; font-size: 1.2rem; font-weight: 750; letter-spacing: -.025em; }
.metric-description { display: block; margin-top: 4px; color: var(--muted); font-size: .8rem; }
.host-overview, .agent-summary, section[aria-labelledby="agent-activity-heading"] .overview-grid {
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 1px; border: 1px solid var(--divider); border-radius: 12px; overflow: hidden;
  background: var(--divider); box-shadow: var(--shadow);
}
.host-overview .metric, .agent-summary .metric, section[aria-labelledby="agent-activity-heading"] .metric {
  border: 0; border-radius: 0; box-shadow: none; padding: 15px 18px; }
.host-overview .metric-value { font-size: 1.4rem; line-height: 1.3; }
.host-overview .metric-description { margin-top: 6px; }
.host-overview dt { font-weight: 650; }
meter { display: block; width: 100%; height: 6px; margin: 8px 0; border: 0; border-radius: 999px;
  background: var(--accent-soft); accent-color: var(--accent); }
meter::-webkit-meter-bar { height: 6px; border: 0; border-radius: 999px; background: var(--accent-soft); }
meter::-webkit-meter-optimum-value { background: var(--accent); }
meter::-webkit-meter-suboptimum-value { background: var(--warning); }
meter::-webkit-meter-even-less-good-value { background: var(--bad); }
meter::-moz-meter-bar { background: var(--accent); }
.metric-value.warning { color: var(--warning); }
.agent-activity-notes { display: flex; flex-wrap: wrap; gap: 4px 20px; align-items: center;
  margin-top: 8px; color: var(--muted); font-size: .8rem; }
.agent-activity-notes p { margin: 0; }
.trust-panel {
  padding: 17px 18px 18px;
}
.trust-disclosure {
  border: 1px solid var(--line);
  border-radius: 12px;
  background: var(--panel);
  box-shadow: var(--shadow);
  overflow: hidden;
}
.trust-disclosure > summary {
  display: flex;
  width: auto;
  align-items: center;
  justify-content: space-between;
  gap: 18px;
  padding: 16px 18px;
  color: var(--text);
  list-style: none;
}
.trust-disclosure > summary::-webkit-details-marker { display: none; }
.trust-disclosure > summary::after {
  content: "+";
  color: var(--accent);
  font-size: 1.25rem;
  line-height: 1;
}
.trust-disclosure[open] > summary { border-bottom: 1px solid var(--line); }
.trust-disclosure[open] > summary::after { content: "−"; }
.trust-summary-label { display: block; font-weight: 750; }
.trust-summary-note { display: block; color: var(--muted); font-size: .85rem; }
.trust-panel > strong { display: block; }
.trust-panel > p { margin: 5px 0 0; color: var(--muted); }
.trust-panel details:not(.event-disclosure) { margin-top: 14px; }
.trust-panel details:not(.event-disclosure) > summary { width: auto; font-weight: 700; }
.trust-panel details:not(.event-disclosure)[open] > summary { margin-bottom: 10px; }
.trust-panel .event-disclosure { margin-top: 14px; }
.trust-panel .trust-actions + .fingerprint { margin-top: 13px; }
.trust-gui { margin: 0; padding-left: 22px; }
.trust-gui li { margin-top: 8px; }
.trust-gui li:first-child { margin-top: 0; }
.trust-panel-public {
  padding: 18px;
  border: 1px solid var(--line);
  border-radius: 12px;
  background: var(--panel);
  box-shadow: var(--shadow);
}
.trust-panel-public > p { margin: 5px 0 0; color: var(--muted); }
.trust-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; margin-top: 15px; }
.trust-download {
  display: inline-block;
  padding: 9px 13px;
  border-radius: 9px;
  background: var(--accent);
  color: var(--panel);
  font-weight: 750;
  text-decoration: none;
}
.fingerprint { display: block; margin-top: 13px; overflow-wrap: anywhere; }
.trust-intro { margin: 10px 0; }
.platform-script { margin-top: 15px; }
.platform-script h3 { margin: 0 0 5px; font-size: .95rem; }
.platform-script pre { margin: 0; max-height: none; user-select: all; }
.access-list {
  list-style: none;
  padding: 0;
  margin: 0;
  overflow: hidden;
  border: 1px solid var(--line);
  border-radius: 12px;
  background: var(--panel);
  box-shadow: var(--shadow);
}
.access-list li {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 2fr);
  gap: 4px 18px;
  padding: 14px 17px;
  border-bottom: 1px solid var(--line);
}
.access-list li:last-child { border: 0; }
.access-list span { grid-column: 2; color: var(--muted); font-size: .88rem; }
.event-list {
  display: grid;
  gap: 9px;
  margin: 0;
  padding: 0;
  list-style: none;
}
.event {
  padding: 15px 17px;
  border: 1px solid var(--line);
  border-radius: 12px;
  background: var(--panel);
  box-shadow: var(--shadow);
}
.event.severity-warning { border-left: 4px solid var(--warning); }
.event.severity-error { border-left: 4px solid var(--bad); }
.event-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.event-head-controls {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  flex: none;
}
.event-ack-form { margin: 0; }
.event-ack-button {
  background: var(--panel);
  color: var(--accent);
  border: 1px solid var(--line);
  font-size: .82rem;
  font-weight: 650;
  padding: 8px 12px;
}
.event-ack-button:hover {
  border-color: var(--accent);
  background: var(--accent-soft);
}
.notifications-toolbar {
  display: flex;
  justify-content: flex-end;
  margin: 0 0 10px;
}
.event-meta { margin: 3px 0 0; color: var(--muted); font-size: .82rem; }
.event-detail { margin: 8px 0 0; }
.event-values { margin: 8px 0 0; color: var(--muted); font-size: .85rem; }
.audit-facts {
  margin-top: 10px;
  padding-top: 10px;
  border-top: 1px solid var(--divider);
}
.event-timing { display: flex; flex-wrap: wrap; gap: 2px 16px; }
.event-actions { margin: 8px 0 0; padding-left: 20px; }
.event-drawers {
  display: grid;
  gap: 8px;
  margin-top: 12px;
  padding-top: 12px;
  border-top: 1px solid var(--divider);
}
.event-disclosure {
  margin: 0;
  border: 1px solid var(--divider);
  border-radius: 8px;
  background: var(--bg);
  overflow: hidden;
}
.event-disclosure > summary {
  display: flex;
  width: 100%;
  align-items: center;
  gap: 10px;
  padding: 8px 12px;
  color: var(--text);
  font-size: .86rem;
  font-weight: 650;
  list-style: none;
}
.event-disclosure > summary::-webkit-details-marker { display: none; }
.event-disclosure > summary:hover { background: var(--accent-soft); }
.event-disclosure > summary .disclosure-title { margin-right: auto; }
.event-disclosure > summary .disclosure-meta {
  flex: none;
  white-space: nowrap;
  color: var(--muted);
  font-size: .78rem;
  font-weight: 500;
}
.event-disclosure > summary::after {
  content: "Show +";
  flex: none;
  color: var(--accent);
  font-size: .78rem;
  font-weight: 700;
}
.event-disclosure[open] > summary { border-bottom: 1px solid var(--divider); }
.event-disclosure[open] > summary::after { content: "Hide −"; }
.event-disclosure-raw > summary { color: var(--muted); }
.event-disclosure-body { padding: 12px; }
.event-disclosure-body > :first-child { margin-top: 0; }
.event-disclosure-body > :last-child { margin-bottom: 0; }
.event-disclosure-body pre {
  margin: 0;
  border: 1px solid var(--divider);
  background: var(--panel);
}
.event > details { margin-top: 0; }
.event > details > pre { margin-top: 0; }
.event-findings { display: grid; gap: 8px; margin: 10px 0 0; padding: 0; list-style: none; }
.event-findings > li {
  border: 1px solid var(--line);
  border-radius: 8px;
  padding: 10px 12px;
  background: var(--panel);
}
.event-facts { display: grid; grid-template-columns: max-content minmax(0, 1fr); gap: 2px 12px;
  margin: 4px 0 0; font-size: .85rem; }
.event-facts dt { color: var(--muted); }
.event-facts dd { margin: 0; }
@media (max-width: 460px) {
  .event-facts { grid-template-columns: minmax(0, 1fr); }
  .event-facts dd { margin-bottom: 4px; }
}
.badge {
  display: inline-block;
  padding: 2px 7px;
  border-radius: 999px;
  background: var(--accent-soft);
  color: var(--accent);
  font-size: .72rem;
  font-weight: 750;
  text-transform: uppercase;
}
.badge.warning { color: var(--warning); }
.badge.error { color: var(--bad); }
.endpoint { margin: 0 0 12px; color: var(--muted); }
.audit-issues {
  margin: 0 0 12px;
  padding: 13px 16px;
  border: 1px solid var(--line);
  border-left: 4px solid var(--bad);
  border-radius: 8px;
  background: var(--panel);
}
.audit-issues strong { display: block; margin-bottom: 4px; }
.audit-issues ul { margin: 0; padding-left: 20px; color: var(--muted); }
code { overflow-wrap: anywhere; }
.empty {
  margin: 0;
  padding: 12px 14px;
  border: 1px dashed var(--line);
  border-radius: 12px;
  color: var(--muted);
}
main > .empty { margin-bottom: 18px; }
.inline-link { color: var(--accent); text-underline-offset: 4px; }
main > .catalog-nav { margin-bottom: 18px; }
button {
  border: 1px solid transparent;
  border-radius: var(--control-radius);
  background: var(--accent);
  color: var(--panel);
  font: inherit;
  font-weight: 750;
  padding: 10px 14px;
  cursor: pointer;
  min-height: var(--control-height);
  max-width: 100%;
  white-space: normal;
  overflow-wrap: anywhere;
}
.account-secondary, .publishing-button.secondary {
  background: var(--panel); color: var(--accent); border: 1px solid var(--accent);
}
.account-section .account-remove, .publishing-button.danger {
  background: var(--panel); color: var(--bad); border: 1px solid var(--bad);
}
button:disabled { opacity: .65; cursor: not-allowed; }
@media (forced-colors: active) {
  :root { --focus-ring: 3px solid Highlight; }
  button, .panel-drawer, .event-disclosure, .disclosure-more > summary { border-color: ButtonText; }
  button:disabled { border-color: GrayText; opacity: 1; }
}

.status {
  margin: 0 0 30px;
  padding: 15px 17px;
  border: 1px solid var(--line);
  border-left: 4px solid var(--accent);
  border-radius: 8px;
  background: var(--panel);
}
.status.complete { border-left-color: var(--ok); }
.status.failed { border-left-color: var(--bad); }
.status p { margin: 2px 0 0; }
details { margin-top: 10px; }
summary { width: fit-content; max-width: 100%; min-height: 44px; padding: 10px 0; cursor: pointer; color: var(--accent); }
pre {
  max-height: 22rem;
  overflow: auto;
  padding: 12px;
  border-radius: 8px;
  background: var(--bg);
  white-space: pre-wrap;
  font-size: .8rem;
}
footer {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  margin-top: 48px;
  padding-top: 18px;
  border-top: 1px solid var(--line);
  color: var(--muted);
  font-size: .85rem;
}
@media (max-width: 900px) {
  main { margin: 0; padding: 24px 20px 48px; }
  .sidebar { position: static; width: auto; padding: 8px 16px; border-right: 0; border-bottom: 1px solid var(--divider); }
}
@media (min-width: 901px) and (max-width: 1150px), (max-width: 700px) {
  .host-overview, .agent-summary, section[aria-labelledby="agent-activity-heading"] .overview-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (min-width: 1151px) {
  .host-overview:has(> .metric:nth-child(6):last-child) { grid-template-columns: repeat(3, minmax(0, 1fr)); }
}
@media (max-width: 560px) {
  main { padding: 14px 16px 40px; }
  header { padding: 16px; }
  .dashboard-header { align-items: start; flex-direction: column; gap: 12px; }
  .dashboard-header .data-header-links { justify-content: start; }
  .dashboard-header .meta { gap: 4px 12px; }
  .dashboard-header .meta div + div { border: 0; padding: 0; }
  .overview-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .metric, .host-overview .metric, section[aria-labelledby="agent-activity-heading"] .metric { padding: 12px; }
  .metric-value, .host-overview .metric-value { font-size: 1.12rem; }
  .section-heading, .event-head { align-items: start; flex-direction: column; gap: 6px; }
  .event-head-controls { width: 100%; justify-content: space-between; }
  .event-head-controls .event-ack-button { width: auto; }
  .meta div { flex-wrap: wrap; border-radius: 12px; }
  .access-list li { grid-template-columns: 1fr; }
  .access-list span { grid-column: 1; }
  button { width: 100%; }
  footer { flex-direction: column; }
}
@media (max-width: 21rem) {
  .overview-grid, section[aria-labelledby="agent-activity-heading"] .overview-grid { grid-template-columns: minmax(0,1fr); }
}
""".strip()

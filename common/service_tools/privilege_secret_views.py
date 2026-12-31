"""Styles, the one script and the building blocks of the Secrets pages.

Everything here turns metadata into HTML. Only `value_row` receives a secret
value, from the page that answers a reveal.
"""

from __future__ import annotations

import base64
from collections.abc import Iterable
from datetime import datetime, timezone
import hashlib
import html
from itertools import groupby
import time
from urllib.parse import urlencode, urlsplit

from common.service_tools.privilege_secrets import count, period
from common.service_tools.web_panel_templates import render_icon
from lib.secret_store import (
    EXPIRY_NOTICE_SECONDS, GROUP_PATTERN, KIND_LABELS, KINDS, LEVEL_SUMMARIES, LEVELS, MAX_DESCRIPTION, NAME_PATTERN, is_agent,
)

PREFIX = "/secrets"
KIND_ICONS = {"login": "login", "value": "token", "ssh-key": "access", "ssh-ca": "certificate"}
KIND_HINTS = {"login": "A username and password", "value": "One token, key or file", "ssh-key": "Agents use it unseen",
              "ssh-ca": "Signs short-lived logins"}
FIELD_LABELS = {"password": "Password", "totp": "One-time code seed", "notes": "Private notes", "value": "Value", "private_key": "Private key"}
ATTRIBUTE_LABELS = {"url": "Address", "username": "Username", "hosts": "Hosts", "principals": "Accounts it may certify",
                    "project": "Project", "public_key": "Public key"}
USE_LABELS = {"read": "Reveals its value to the agent", "sign": "Connects without revealing the key",
              "certify": "Issues short-lived certificates without revealing the key"}
TABS = (("", "Secrets"), ("/groups", "Groups"), ("/log", "Use log"), ("/import", "Import"), ("/export", "Export"))
# What each log record says happened, before the name it happened to.
LOG_VERBS = {"read": "read", "sign": "connected with", "certify": "signed a certificate with", "revealed": "viewed",
             "granted": "allowed the use of", "ended": "ended access to", "replaced": "replaced the value of",
             "group saved": "saved the group", "group deleted": "deleted the group"}

# The only script on these pages. Its hash goes into the page's policy, and it
# runs only where a value is visible.
SCRIPT = """const status = document.querySelector("[data-copied]");
for (const button of document.querySelectorAll("button[data-copy]")) button.addEventListener("click", async () => {
  const source = document.getElementById(button.dataset.copy), label = button.querySelector("[data-label]");
  try { await navigator.clipboard.writeText(source.textContent); label.textContent = "Copied"; }
  catch { getSelection().selectAllChildren(source); label.textContent = "Selected"; }
  status.textContent = button.textContent;
  setTimeout(() => { label.textContent = "Copy"; }, 2500);
});
const opened = Date.now(), hide = document.querySelector("[data-hide]"), code = document.querySelector("[data-codes]");
const tick = () => {
  const passed = (Date.now() - opened) / 1000, left = Math.max(0, Math.ceil(hide.dataset.hide - passed));
  hide.textContent = `Hides in ${Math.floor(left / 60)}:${String(left % 60).padStart(2, "0")}`;
  if (!code) return;
  const codes = code.dataset.codes.split(" "), every = Number(code.dataset.period), since = passed + every - code.dataset.left;
  const current = codes[Math.min(Math.floor(since / every), codes.length - 1)];
  if (code.textContent !== current) code.textContent = current;
  document.getElementById("code-left").textContent = `Changes in ${Math.ceil(every - since % every)} seconds`;
};
tick(); setInterval(tick, 500);"""
SCRIPT_SOURCE = "'sha256-" + base64.b64encode(hashlib.sha256(SCRIPT.encode()).digest()).decode() + "'"

STYLE = """
.secret-header{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:14px 24px}
.secret-heading{display:flex;align-items:center;gap:14px;min-width:0;flex:1 1 20rem}
.secret-heading>div{min-width:0}
.secret-heading h1{margin:0;overflow-wrap:anywhere}
.secret-heading .secret-prefix{letter-spacing:-.02em}
.secret-crumb{margin:0 0 2px;font-size:.86rem;font-weight:600}
.secret-lede{max-width:62ch;margin:4px 0 0;color:var(--muted);font-size:.93rem}
.secret-tile{display:grid;place-items:center;flex:none;width:44px;height:44px;border-radius:10px;background:var(--section-soft);color:var(--section-ink)}
.secret-tile svg{width:24px;height:24px}
.secret-hidden{position:absolute;width:1px;height:1px;margin:-1px;overflow:hidden;clip-path:inset(50%);white-space:nowrap}
.secret-page{container:secret-page / inline-size;font-size:.93rem}
.secret-page h2{margin:0;font-size:1.05rem;letter-spacing:-.01em}
.secret-page p{margin:0}
.secret-page .notice{display:grid;gap:4px;margin:0 0 16px;padding:12px 16px}
.secret-page .notice.is-quiet{border-color:var(--line);background:var(--panel)}
.secret-prefix{color:var(--muted);font-weight:500}
.secret-note{color:var(--muted);font-size:.86rem}

.secret-actions{display:flex;flex-wrap:wrap;align-items:center;gap:8px}
.secret-actions form,.secret-page form{margin:0}
:is(a,button).secret-button{display:inline-flex;align-items:center;justify-content:center;gap:8px;box-sizing:border-box;min-height:44px;margin:0;
  padding:8px 14px;border:1px solid var(--line);border-radius:8px;background:var(--panel);color:var(--text);
  font:inherit;font-size:.93rem;font-weight:650;line-height:1.3;white-space:nowrap;text-decoration:none;cursor:pointer}
:is(a,button).secret-button:not(:disabled):hover{border-color:var(--accent);background:var(--accent-soft);color:var(--text)}
:is(a,button).secret-button.is-primary{border-color:var(--accent);background:var(--accent);color:var(--panel)}
:is(a,button).secret-button.is-primary:not(:disabled):hover{border-color:var(--text);background:var(--text);color:var(--panel)}
:is(a,button).secret-button.is-quiet{padding-inline:10px;border-color:transparent;background:transparent;color:var(--accent);font-size:.86rem}
:is(a,button).secret-button.is-danger{border-color:var(--bad);color:var(--bad)}
:is(a,button).secret-button.is-danger:not(:disabled):hover{background:var(--bad);color:var(--panel)}
.secret-button svg{width:18px;height:18px;flex:none}

nav.secret-tabs{display:flex;flex-wrap:wrap;gap:4px;margin:0 0 18px}
nav.secret-tabs a{display:inline-flex;align-items:center;min-height:44px;box-sizing:border-box;text-decoration:none}

.secret-panel{min-width:0;margin:0 0 16px;border:1px solid var(--divider);border-radius:12px;background:var(--panel)}
.secret-panel>:is(h2,p,form,.secret-body){margin:0;padding:16px 18px}
.secret-page .secret-panel>h2:not(.secret-day){padding:14px 18px 0}
.secret-panel>:is(h2,p)+:is(p,form,.secret-body){padding-top:8px}
.secret-panel>p:has(+:is(form,.secret-body)){padding-bottom:4px}
.secret-panel-head{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px 16px;padding:12px 18px;border-bottom:1px solid var(--divider)}
.secret-body{display:grid;gap:12px}

/* How much stands between an agent and a value, as basalt columns. */
.secret-level{display:inline-flex;align-items:center;gap:8px;color:var(--text);font-weight:600;white-space:nowrap}
.secret-mark{width:22px;height:20px;flex:none;color:var(--sea);fill:currentColor}
.secret-mark .is-low{opacity:.22}
.secret-standing{display:grid;grid-template-columns:auto minmax(0,1fr);gap:4px 14px;align-items:center}
.secret-standing .secret-mark{width:44px;height:40px}
.secret-standing strong{display:block;font-size:1.05rem}

.secret-access{margin:0 0 16px;border:1px solid var(--divider);border-radius:12px;background:var(--panel);overflow:hidden}
.secret-access>h2{padding:14px 18px 10px}
ul.secret-access-list{margin:0;padding:0;border:0;border-radius:0;background:none;list-style:none}
.secret-access-list li{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px 20px;margin:0;padding:12px 18px;border-top:1px solid var(--divider)}
.secret-access-list li>div{flex:1 1 18rem;min-width:0}
.secret-access.is-waiting{border-color:var(--stone);background:var(--stone-soft)}
.secret-access.is-waiting li{border-color:color-mix(in srgb,var(--stone) 25%,transparent)}
.secret-access blockquote{margin:4px 0 0;color:var(--text)}
.secret-access footer{margin:0;padding:10px 18px;border-top:1px solid var(--divider);background-image:none}

.secret-filters{display:flex;flex-wrap:wrap;align-items:center;gap:10px 16px;padding:12px 14px;border-bottom:1px solid var(--divider)}
.secret-views{display:flex;flex-wrap:wrap;gap:2px;padding:3px;border-radius:10px;background:var(--bg)}
.secret-views a{display:inline-flex;align-items:center;min-height:38px;padding:2px 12px;border-radius:7px;color:var(--muted);font-size:.86rem;font-weight:600;text-decoration:none}
.secret-views a:hover{color:var(--accent)}
.secret-views a[aria-current]{background:var(--panel);color:var(--text);box-shadow:0 0 0 1px var(--divider)}
.secret-search{display:flex;flex:1 1 32rem;flex-wrap:wrap;gap:8px}
.secret-search input{flex:1 1 7rem}
.secret-search select{flex:0 1 8.6rem}
.secret-page :is(input:not([type=checkbox],[type=radio]),select,textarea){box-sizing:border-box;width:100%;min-width:0;min-height:44px;margin:0;padding:8px 11px;
  border:1px solid var(--line);border-radius:8px;background:var(--panel);color:var(--text);font:inherit;font-weight:400}
.secret-search :is(input,select):is(input,select){width:auto}
.secret-page :is(input,textarea)::placeholder{color:var(--muted);opacity:1}
.secret-page input[aria-invalid]{border-color:var(--bad);box-shadow:inset 3px 0 var(--bad)}

.secret-row{display:grid;grid-template-columns:24px minmax(0,1fr) minmax(0,11.4rem) 7rem 8.4rem 8.4rem;gap:4px 14px;align-items:center}
.secret-columns{padding:8px 14px 8px 18px;color:var(--muted);font-size:.8rem;font-weight:600}
.secret-columns span:first-child{grid-column:1/3}
.secret-group-head{display:flex;flex-wrap:wrap;align-items:baseline;gap:2px 12px;padding:9px 18px;border-block:1px solid var(--divider);background:var(--bg)}
.secret-page .secret-group-head h2,.secret-page h2.secret-day{font-size:.93rem}
.secret-group-head h2 a{color:inherit;text-decoration-color:var(--line)}
.secret-catalog section{margin:0}
ul.secret-list{margin:0;padding:0;border:0;border-radius:0;background:none;list-style:none}
.secret-list li{position:relative;margin:0;padding:8px 14px 8px 18px;min-height:60px;scroll-margin-top:30vh}
.secret-list li+li{border-top:1px solid var(--divider)}
.secret-list li:hover{background:color-mix(in srgb,var(--accent-soft) 40%,transparent)}
.secret-list li:target{background:var(--accent-soft)}
.secret-list li>svg{width:20px;height:20px;color:var(--muted)}
.secret-list form{justify-self:end}
.secret-name{min-width:0}
.secret-name a{color:var(--text);font-weight:650;text-decoration:none}
.secret-name a:hover{text-decoration:underline}
/* The whole row opens the secret; its own controls stay above that. */
.secret-name a::after{content:"";position:absolute;inset:0}
.secret-name a:focus-visible{outline:0}
.secret-name a:focus-visible::after{outline:3px solid var(--accent);outline-offset:-3px}
.secret-list form{position:relative}
.secret-name p{display:-webkit-box;-webkit-box-orient:vertical;-webkit-line-clamp:2;overflow:hidden;color:var(--muted);font-size:.86rem}
.secret-place{min-width:0;font-size:.86rem;overflow-wrap:anywhere}
.secret-place small,.secret-when small{display:block;font-size:.8rem;color:var(--muted)}
.secret-when{font-size:.86rem}
.secret-soon,.secret-when .secret-soon{color:var(--warning);font-weight:600}
.secret-panel>.secret-found{display:flex;flex-wrap:wrap;gap:2px 14px;padding:9px 18px;border-bottom:1px solid var(--divider);font-size:.86rem}
.secret-empty{display:grid;justify-items:center;gap:12px;padding:44px 20px;text-align:center}
.secret-empty p{max-width:52ch;color:var(--muted)}
.secret-pager{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px 16px;padding:8px 18px;border-top:1px solid var(--divider)}

.secret-split{display:grid;grid-template-columns:minmax(0,1fr) 20rem;grid-template-rows:auto 1fr;gap:0 16px;align-items:start}
.secret-split>aside{grid-column:2;grid-row:1/3}
.secret-split>:not(aside){grid-column:1}
.secret-split.is-form{grid-template-columns:minmax(0,1fr) 22rem;grid-template-rows:auto auto 1fr}
.secret-split.is-form>aside{grid-row:1/4}
.secret-sheet,.secret-facts{margin:0;padding:0;border:0;border-radius:0;background:none}
.secret-sheet>div{display:grid;grid-template-columns:9rem minmax(0,1fr) auto;gap:4px 14px;align-items:center;min-height:56px;padding:6px 14px 6px 18px}
.secret-sheet>div+div{border-top:1px solid var(--divider)}
.secret-sheet :is(dt,dd),.secret-facts :is(dt,dd){margin:0;font-size:inherit;overflow-wrap:anywhere}
.secret-sheet dt,.secret-facts dt{color:var(--muted);font-size:.86rem;font-weight:400}
.secret-page .notice code{white-space:nowrap}
.secret-sheet dd{white-space:normal}
.secret-sheet .is-block{align-items:start;padding-block:12px}
.secret-sheet .is-block dt{padding-top:10px}
.secret-sheet dd.secret-actions{gap:0}
.secret-mask{letter-spacing:.12em;color:var(--muted)}
.secret-value{display:inline-block;max-width:100%;margin:0;padding:0;border:0;background:none;color:var(--text);
  font:1.05rem/1.5 "DejaVu Sans Mono",ui-monospace,monospace;white-space:pre-wrap;overflow-wrap:anywhere;user-select:all}
pre.secret-value{display:block;max-height:22rem;overflow:auto;padding:10px 12px;border-radius:8px;background:var(--bg);font-size:.86rem}
.secret-plain{font-family:"DejaVu Sans Mono",ui-monospace,monospace;font-size:.86rem;overflow-wrap:anywhere}
.secret-visible{position:relative}
.secret-visible::after{content:"";position:absolute;inset:auto 0 -1px 0;height:2px;background:var(--accent);transform-origin:left;animation:secret-hide var(--secret-seconds) linear forwards}
@keyframes secret-hide{to{transform:scaleX(0)}}
@media(prefers-reduced-motion:reduce){.secret-visible::after{animation:none;content:none}}
.secret-facts{display:grid;gap:10px}
.secret-facts>div{display:grid;grid-template-columns:7rem minmax(0,1fr);gap:4px 12px}
.secret-facts dt{line-height:1.6}

.secret-panel>.secret-day{padding:9px 18px;border-bottom:1px solid var(--divider);background:var(--bg)}
.secret-events+.secret-day{border-top:1px solid var(--divider)}
ul.secret-events{margin:0;padding:0;border:0;background:none;list-style:none}
.secret-events li{display:grid;grid-template-columns:3.6rem minmax(0,1fr);gap:0 14px;margin:0;padding:9px 18px}
.secret-events li+li,.secret-groups li+li{border-top:1px solid var(--divider)}
ul.secret-groups{margin:0;padding:0;border:0;background:none;list-style:none}
.secret-groups li{margin:0;padding:12px 18px 6px}
.secret-events.is-relative li{grid-template-columns:minmax(0,1fr) auto}
.secret-events time{color:var(--muted);font-size:.86rem;line-height:1.7;font-variant-numeric:tabular-nums}
.secret-events small{display:block;color:var(--muted);font-size:.86rem}

.secret-form{max-width:46rem}
.secret-fields{display:grid;gap:16px}
.secret-pair{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,15rem),1fr));gap:16px}
.secret-fields label:not(.approval-option,.secret-choice){display:grid;gap:5px;align-content:start;font-weight:600}
.secret-fields small{font-size:.83rem;font-weight:400;color:var(--muted)}
.secret-fields .secret-error{color:var(--bad);font-weight:600}
.secret-page .secret-fields textarea:not([hidden]){min-height:7.5rem;font-family:"DejaVu Sans Mono",ui-monospace,monospace;font-size:.86rem;resize:vertical}
.secret-page ::file-selector-button{margin:-2px 12px -2px 0;padding:5px 11px;border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--text);font:inherit;font-size:.86rem;font-weight:600;cursor:pointer}
.secret-page .approval-option{min-height:44px;box-sizing:border-box;padding:9px 10px;font-weight:400}
.secret-fields:has([name=generate]:checked) .secret-typed{opacity:.5}
.secret-page fieldset{min-width:0;margin:0;padding:0;border:0;border-radius:0;background:none}
.secret-page legend{padding:0;margin-bottom:6px;font-weight:600}
.secret-choices{display:grid;gap:8px}
.secret-choice{position:relative;display:grid;grid-template-columns:auto minmax(0,1fr);gap:0 12px;align-items:center;min-height:44px;padding:11px 13px;
  border:1px solid var(--divider);border-radius:10px;color:var(--text);font-weight:400;text-decoration:none;cursor:pointer}
.secret-choice strong{display:block}
.secret-choice input{position:absolute;inset:0;width:100%;height:100%;margin:0;opacity:0;cursor:pointer}
.secret-choice>svg:not(.secret-mark){width:22px;height:22px;color:var(--section-ink)}
.secret-choice:hover{border-color:var(--accent)}
.secret-choice:is([aria-current],:has(:checked)){border-color:var(--accent);background:var(--accent-soft);box-shadow:inset 0 0 0 1px var(--accent)}
.secret-choice:has(:focus-visible){outline:3px solid var(--accent);outline-offset:2px}
.secret-kinds{grid-template-columns:repeat(4,minmax(0,1fr));margin:0 0 16px}
.secret-kinds .secret-choice{background:var(--panel)}
.secret-kinds .secret-choice[aria-current]{background:var(--accent-soft)}
.secret-page details>summary{display:flex;align-items:center;gap:8px;min-height:44px;color:var(--accent);font-weight:600;cursor:pointer;list-style:none}
.secret-page details>summary::-webkit-details-marker{display:none}
.secret-page details>summary::before{content:"";width:7px;height:7px;margin:0 3px;border:solid currentColor;border-width:0 2px 2px 0;transform:rotate(-45deg)}
.secret-page details[open]>summary::before{transform:rotate(45deg)}
.secret-page details>.secret-fields{padding-top:6px}
.secret-group-row{display:grid;grid-template-columns:minmax(0,1fr) auto 6rem;gap:4px 16px;align-items:center}
.secret-group-row~details form{max-width:32rem;padding-bottom:12px}
.secret-table{width:100%;border-collapse:collapse;font-size:.9rem}
.secret-table :is(th,td){padding:9px 18px;border-top:1px solid var(--divider);text-align:left;vertical-align:top}
.secret-table th{color:var(--muted);font-size:.83rem;white-space:nowrap}
.secret-scroll{max-width:100%;overflow-x:auto;container:secret-table / inline-size}
/* Too narrow for columns: each row becomes a short block instead of slivers. */
@container secret-table (width < 560px){
  .secret-table thead{display:none}
  .secret-table :is(tbody,td){display:block}
  .secret-table tr{display:grid;gap:5px 14px;padding:12px 18px;border-top:1px solid var(--divider)}
  .secret-table tr:first-child{border-top:0}
  .secret-table td{padding:0;border:0}
  .secret-table.is-paired tr{grid-template-columns:minmax(0,1fr) auto}
  .secret-table.is-paired td:nth-child(even){text-align:right}
}

@container secret-page (width < 780px){
  .secret-split{display:block}
  .secret-columns{display:none}
  .secret-list .secret-row{grid-template-columns:20px minmax(0,1fr) auto;align-items:start;gap:2px 12px;padding:11px 8px 11px 14px}
  .secret-list li>svg{margin-top:2px}
  .secret-list form{grid-column:3;grid-row:1/3}
  .secret-list :is(.secret-name,.secret-row-facts){grid-column:2}
  .secret-row-facts{display:flex;flex-wrap:wrap;align-items:center;gap:2px 16px;font-size:.86rem}
  .secret-row-facts .secret-mark{width:18px;height:16px}
  .secret-row-facts .secret-level{order:-1;gap:6px}
  .secret-columns+section .secret-group-head{border-top:0}
  .secret-row-facts .secret-place:empty,.secret-place small{display:none}
  .secret-row-facts .secret-when small{display:inline;margin-left:10px}
  .secret-kinds{grid-template-columns:repeat(2,minmax(0,1fr))}
}
@container secret-page (width >= 780px){.secret-row-facts{display:contents}.secret-columns+.secret-list{border-top:1px solid var(--divider)}}
@container secret-page (width < 480px){
  .secret-list .secret-button span,.secret-kinds small{display:none}
  .secret-search{flex-basis:100%}.secret-search input{flex-basis:100%}.secret-search select{flex:1 1 6rem;padding-inline:7px}
  .secret-views{flex:1 1 100%}.secret-views a{flex:1 1 auto;justify-content:center;padding-inline:4px;font-size:.83rem}
  .secret-sheet>div{grid-template-columns:minmax(0,1fr) auto}
  .secret-sheet dt{grid-column:1/-1;padding-top:4px}.secret-sheet .is-block dt{padding-top:0}
  .secret-sheet>.is-block{grid-template-columns:minmax(0,1fr)}.secret-sheet .is-block .secret-actions{margin-left:-10px}
  .secret-group-row{grid-template-columns:minmax(0,1fr) auto}.secret-group-row>div{grid-column:1/-1}
  .secret-events.is-relative li{grid-template-columns:minmax(0,1fr)}
}
@container secret-page (width < 300px){.secret-kinds{grid-template-columns:minmax(0,1fr)}}
@media(max-width:560px){
  .secret-header .secret-tile{display:none}
  nav.secret-tabs{gap:0;justify-content:space-between}nav.data-tabs.secret-tabs a{padding:8px 6px;font-size:.83rem}
}
@media(forced-colors:active){.secret-choice:is([aria-current],:has(:checked)),.secret-views a[aria-current]{outline:2px solid Highlight}.secret-mark{color:CanvasText}}
"""


def escape(value: object) -> str:
    return html.escape(str(value), quote=True)


def address(path: str = "", **query: object) -> str:
    """A link within these pages, ready for an attribute."""
    given = {key: value for key, value in query.items() if value}
    return escape(PREFIX + path + ("?" + urlencode(given) if given else ""))


# Time

def moment(value: float) -> str:
    return datetime.fromtimestamp(value, timezone.utc).strftime("%d %b %Y, %H:%M UTC")


def distance(seconds: float) -> str:
    """A rounded length of time, such as 3 hours."""
    for size, name in ((365 * 86400, "year"), (30 * 86400, "month"), (86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= size:
            return count(int(seconds // size), name)
    return "less than a minute"


def when(value: float) -> str:
    """How far away a moment is, with the exact time on hover and for scripts."""
    passed = time.time() - value
    if passed >= 0:
        text = "just now" if passed < 60 else distance(passed) + " ago"
    else:
        # Round up what is left, so a week stays "7 days" and not "6 days".
        text = "in " + distance(-passed + 59)
    stamp = datetime.fromtimestamp(value, timezone.utc).isoformat()
    return f'<time datetime="{stamp}" title="{moment(value)}">{text}</time>'


# Marks and names

def level_mark(level: str) -> str:
    """Raise one more column for each step that keeps agents out."""
    raised = LEVELS.index(level)
    columns = ''.join(f'<path{"" if number < raised else " class=is-low"} d="M{1 + 7 * number} {top}l3-2 3 2V17l-3 2-3-2Z"/>'
                      for number, top in enumerate((7, 3, 5)))
    return f'<svg class="secret-mark" viewBox="0 0 22 20" aria-hidden="true" focusable="false">{columns}</svg>'


def level_badge(level: str) -> str:
    return f'<span class="secret-level">{level_mark(level)}{level.capitalize()}</span>'


def standing(level: str, *, archived: bool = False) -> str:
    """The level of one secret, large, with what it means."""
    meaning = "Applies again if you restore this secret." if archived else LEVEL_SUMMARIES[level]
    return (f'<div class="secret-standing">{level_mark(level)}<p><strong>{level.capitalize()}</strong></p></div>'
            f'<p>{escape(meaning)}</p>')


def shown_name(name: str) -> str:
    """Quiet the path of a name, so the part that differs stands out. Long names wrap at their slashes."""
    path, slash, leaf = name.rpartition("/")
    return (f'<span class="secret-prefix">{escape(path + slash).replace("/", "/<wbr>")}</span>' if slash else "") + escape(leaf)


def icon_label(icon: str, label: str) -> str:
    return f'{render_icon(icon)}<span>{escape(label)}</span>'


# Page frame

def header(heading: str, *, lede: str = "", actions: str = "", icon: str = "access", crumb: bool = True) -> str:
    """The page's title. Heading and lede are HTML that the caller has escaped."""
    back = f'<p class="secret-crumb"><a href="{PREFIX}">All secrets</a></p>' if crumb else ""
    return (f'<header class="secret-header"><div class="secret-heading"><span class="secret-tile">{render_icon(icon)}</span><div>{back}<h1>{heading}</h1>'
            + (f'<p class="secret-lede">{lede}</p>' if lede else "") + '</div></div>'
            + (f'<div class="secret-actions">{actions}</div>' if actions else "") + '</header>')


def section_header(overview: dict | None = None) -> str:
    """The title that every part of the section shares."""
    lede = "Logins, tokens and keys that stay on this machine."
    if overview and overview["active"]:
        few = f'{overview["open"]} of {count(overview["active"], "secret")}' if overview["open"] else "none of these"
        lede = "Agents can use " + (f'<a href="{address(level="open")}">{few}</a>' if overview["open"] else few) + " without asking you."
    return header("Secrets", lede=lede, crumb=False, actions=f'<a class="secret-button is-primary" href="{PREFIX}/new">Add a secret</a>')


def tabs(current: str) -> str:
    return '<nav class="data-tabs secret-tabs" aria-label="Secrets">' + ''.join(
        f'<a href="{PREFIX}{path}"' + (' aria-current="page"' if path == current else "") + f'>{label}</a>' for path, label in TABS) + '</nav>'


def alert(message: str) -> str:
    return f'<p class="notice" role="alert">{escape(message)}.</p>'


def notices(overview: dict) -> str:
    """What needs the owner's attention, problems before reminders."""
    def link(name: str) -> str:
        return f'<a href="{address(q=name)}">{escape(name)}</a>'

    urgent, quiet = [], []
    if overview["disabled"]:
        urgent.append("The broker policy refuses requests for access. Agents can still use open secrets.")
    if overview["unprotected"]:
        urgent.append(f'<strong>New access is refused because {escape(overview["unprotected"])}.</strong> '
                      'Check privileged groups and sudo rules. Password-required sudo is allowed if only the operator '
                      'can authenticate. To remove sudo on an agent VM, use <code>--web-panel --privilege-broker</code>.')
    if overview["damaged"]:
        urgent.append(f'{count(len(overview["damaged"]), "stored file")} could not be read. Restore from a backup.')
    if overview["expiring"]:
        quiet.append("Expires within a week: " + ", ".join(map(link, overview["expiring"])) + ".")
    for copy, original in overview["copied"].items():
        quiet.append(f"{link(copy)} holds the same value as your secret {link(original)}.")
    return ''.join(f'<div class="notice{style}">' + ''.join(f'<p>{message}</p>' for message in messages) + '</div>'
                   for style, messages in (("", urgent), (" is-quiet", quiet)) if messages)


# Access

def waiting(requests: list[dict]) -> str:
    """Requests that only the owner can decide."""
    rows = ""
    for request in requests:
        plan = request["plan"]
        parameters, number = plan["parameters"], len(plan["secrets"])
        subject = (f'use <strong>{escape(parameters["name"])}</strong>' + (f' ({count(number, "secret")})' if parameters["target"] == "group" else "")
                   + f' for {period(parameters["seconds"])}' if plan["operation"] == "secret.grant" else
                   "archive " + (f'<strong>{escape(plan["secrets"][0]["name"])}</strong>' if number == 1 else count(number, "secret")))
        rows += (f'<li><div><p><strong>{escape(parameters["holder"]["label"])}</strong> asks to {subject}</p>'
                 f'<blockquote>“{escape(request["reason"])}”</blockquote></div>'
                 f'<a class="secret-button is-primary" href="/requests/{request["id"]}">Review<span class="secret-hidden"> the request from '
                 f'{escape(parameters["holder"]["label"])}</span></a></li>')
    return (f'<section class="secret-access is-waiting" aria-labelledby="waiting"><h2 id="waiting">Waiting for you</h2>'
            f'<ul class="secret-access-list">{rows}</ul></section>') if rows else ""


def access_rows(grants: list[dict], end, *, one: bool = False) -> str:
    """Who has access now. `end` renders the button for one grant."""
    rows = ""
    for row in grants:
        if one:
            what = f' through the group {escape(row["target"])}' if row["group"] else ""
        else:
            what = f' can use <strong>{escape(row["target"])}</strong>' + (f' ({count(row["secrets"], "secret")})' if row["group"] else "")
        rows += (f'<li><div><p><strong>{escape(row["holder"])}</strong>{what}</p>'
                 f'<p class="secret-note">Ends {when(row["expires"])}</p></div>{end(row)}</li>')
    return f'<ul class="secret-access-list">{rows}</ul>'


# The list

def catalog_row(row: dict, action: str) -> str:
    """One secret: what it is, whose account, who may use it and when that last happened."""
    archived, attributes = row.get("archived"), row["attributes"]
    location = urlsplit(attributes["url"]).netloc or attributes["url"] if attributes.get("url") else ""
    hosts = attributes.get("hosts", [])
    if not location and hosts:
        location = hosts[0] + (f" and {len(hosts) - 1} more" if len(hosts) > 1 else "")
    account = attributes.get("username") or ", ".join(attributes.get("principals", []))
    place = escape(account or location) + (f'<small>{escape(location)}</small>' if account and location else "")
    at = archived["at"] if archived else row["used"]
    last = f'<span class="secret-hidden">{"Archived" if archived else "Last used"} </span>{when(at)}' if at else "Never used"
    if row["expires"] and not archived and row["expires"] - time.time() <= EXPIRY_NOTICE_SECONDS:
        last += f'<small class="secret-soon">Expires {when(row["expires"])}</small>'
    return (f'<li class="secret-row" id="s-{row["id"]}">{render_icon(KIND_ICONS[row["kind"]], label=KIND_LABELS[row["kind"]])}'
            f'<div class="secret-name"><a href="{PREFIX}/{row["id"]}">{shown_name(row["name"])}</a>'
            + (f'<p>{escape(row["description"])}</p>' if row["description"] else "")
            + f'</div><div class="secret-row-facts"><span class="secret-place">{place}</span>{level_badge(row["level"])}'
            f'<span class="secret-when">{last}</span></div>{action}</li>')


def catalog_columns(archived: bool) -> str:
    return ('<div class="secret-row secret-columns" aria-hidden="true"><span>Secret</span><span>Account</span><span>Agent access</span>'
            f'<span>{"Archived" if archived else "Last used"}</span></div>')


def pager(offset: int, shown: int, total: int | None, more: bool, parameters: dict, path: str = "", *, size: int = 25) -> str:
    links = ""
    if offset:
        links += f'<a class="secret-button" href="{address(path, **parameters, offset=max(0, offset - size))}">Previous</a>'
    if more:
        links += f'<a class="secret-button" href="{address(path, **parameters, offset=offset + shown)}">Next</a>'
    if not links:
        return ""
    where = f"{offset + 1} to {offset + shown}" + (f" of {total}" if total is not None else "")
    return f'<nav class="secret-pager" aria-label="Pages"><span class="secret-note">{where}</span><div class="secret-actions">{links}</div></nav>'


# One secret

def sheet_row(label: str, content: str, action: str = "", *, block: bool = False) -> str:
    return (f'<div{" class=is-block" if block else ""}><dt>{escape(label)}</dt><dd>{content}</dd>'
            + (f'<dd class="secret-actions">{action}</dd>' if action else "") + '</div>')


def copy_button(source: str, label: str) -> str:
    return (f'<button class="secret-button is-quiet" type="button" data-copy="{source}">{render_icon("copy")}'
            f'<span data-label>Copy</span><span class="secret-hidden"> {escape(label.lower())}</span></button>')


def attribute_rows(entry: dict, *, copy: bool) -> str:
    """The descriptive fields. Agents write their own, so those addresses are not links."""
    rows = ""
    for key, value in entry["attributes"].items():
        label, shown = ATTRIBUTE_LABELS[key], ", ".join(value) if isinstance(value, list) else value
        content = f'<span id="at-{key}"' + (' class="secret-plain"' if key == "public_key" else "") + f'>{escape(shown)}</span>'
        if key == "url" and urlsplit(value).scheme in {"http", "https"} and not is_agent(entry):
            content = f'<a href="{escape(value)}" target="_blank" rel="noopener noreferrer">{content}</a>'
        rows += sheet_row(label, content, copy_button(f"at-{key}", label) if copy else "")
    return rows


def masked_rows(entry: dict) -> str:
    dots = '<span class="secret-mask" aria-hidden="true">••••••••</span><span class="secret-hidden">Hidden</span>'
    return ''.join(sheet_row(FIELD_LABELS[name], dots) for name in entry["fields"])


def value_row(name: str, value: bytes, download: str = "") -> str:
    """One value in full, with a way to copy it. Binary data can only be downloaded."""
    label = FIELD_LABELS[name]
    try:
        text = value.decode("utf-8")
    except UnicodeDecodeError:
        return sheet_row(label, "This is binary data. Download it instead.", download)
    block = "\n" in text or len(text) > 200
    tag = "pre" if block else "span"
    return sheet_row(label, f'<{tag} class="secret-value" id="value-{name}">{escape(text)}</{tag}>',
                     copy_button(f"value-{name}", label) + download, block=block)


def code_row(codes: list[str], every: int, left: float) -> str:
    """The current one-time code. The script moves on to the next when it changes."""
    content = (f'<span class="secret-value" id="value-code" data-codes="{" ".join(codes)}" data-period="{every}" data-left="{left:.1f}">{codes[0]}</span>'
               f'<p class="secret-note" id="code-left">Changes in {int(left) + 1} seconds</p>')
    return sheet_row("One-time code", content, copy_button("value-code", "One-time code"))


def facts(rows: Iterable[tuple[str, str]]) -> str:
    """Labelled facts; each value is HTML and empty ones are left out."""
    return '<dl class="secret-facts">' + ''.join(f'<div><dt>{label}</dt><dd>{value}</dd></div>' for label, value in rows if value) + '</dl>'


# Forms

def field(name: str, label: str, values: dict, *, required: bool = False, hint: str = "", pattern: str = "", limit: int = 0, error: str = "") -> str:
    described = f' aria-describedby="hint-{name}"' if hint or error else ""
    return (f'<label>{escape(label)}<input name="{name}" value="{escape(values.get(name) or "")}" autocomplete="off" autocapitalize="none" spellcheck="false"{described}'
            + (" required" if required else "") + (f' pattern="{escape(pattern)}" title="{escape(hint)}"' if pattern else "")
            + (f' maxlength="{limit}"' if limit else "") + (' aria-invalid="true" autofocus' if error else "") + '>'
            + (f'<small id="hint-{name}">' + (f'<span class="secret-error">{escape(error)}.</span> ' if error else "") + f'{escape(hint)}</small>' if hint or error else "")
            + '</label>')


def name_field(values: dict, *, agent: bool = False, error: str = "") -> str:
    """Checked in the browser too, because a refused form loses the value typed into it."""
    pattern = ("" if agent else "(?!agent/)") + browser_pattern(NAME_PATTERN.pattern)
    return field("name", "Name", values, required=True, pattern=pattern, error=error,
                 hint="Lowercase, with slashes to organize it, such as example/registry-token." + ("" if agent else " Not under agent/."))


def group_name_field(values: dict) -> str:
    return field("name", "Name", values, required=True, pattern=browser_pattern(GROUP_PATTERN.pattern),
                 hint="Lowercase letters, digits and dashes, such as example-lab.")


def description_field(values: dict, *, error: str = "") -> str:
    return field("description", "Description", values, limit=MAX_DESCRIPTION, error=error, hint="What it is for. Agents read this, so leave the value out.")


def browser_pattern(pattern: str) -> str:
    """HTML compiles patterns with the v flag, which reserves a bare dash in a class."""
    return pattern.removesuffix(r"\Z").replace("._-]", r"._\-]").replace("9-]", r"9\-]")


def area(name: str, label: str, hint: str = "") -> str:
    # Spell checking could send a value to a browser vendor.
    return (f'<label>{escape(label)}<textarea name="{name}" autocomplete="off" autocapitalize="none" spellcheck="false"></textarea>'
            + (f'<small>{escape(hint)}</small>' if hint else "") + '</label>')


def hidden_field(name: str, label: str, *, hint: str = "", complete: str = "off", attributes: str = "") -> str:
    return (f'<label>{escape(label)}<input type="password" name="{name}" autocomplete="{complete}"{attributes}>'
            + (f'<small>{escape(hint)}</small>' if hint else "") + '</label>')


def select(name: str, label: str, options: list[tuple[str, str]], chosen: str, *, hint: str = "", keep: bool = False, visible: bool = True) -> str:
    if keep and chosen not in {value for value, _label in options}:
        options = [*options, (chosen, period(int(chosen)))]
    inner = f'<select name="{name}"' + ("" if visible else f' aria-label="{escape(label)}"') + '>' + ''.join(
        f'<option value="{escape(value)}"' + (" selected" if value == chosen else "") + f'>{escape(caption)}</option>' for value, caption in options) + '</select>'
    return f'<label>{escape(label)}{inner}' + (f'<small>{escape(hint)}</small>' if hint else "") + '</label>' if visible else inner


def checkbox(name: str, label: str) -> str:
    return f'<label class="approval-option"><input type="checkbox" name="{name}" value="1"> <span>{escape(label)}</span></label>'


def kind_choice(current: str) -> str:
    return '<nav class="secret-choices secret-kinds" aria-label="Kind of secret">' + ''.join(
        f'<a class="secret-choice" href="{address("/new", kind=kind)}"' + (' aria-current="page"' if kind == current else "")
        + f'>{render_icon(KIND_ICONS[kind])}<span><strong>{label}</strong><small class="secret-note">{KIND_HINTS[kind]}</small></span></a>'
        for kind, label in KIND_LABELS.items()) + '</nav>'


def level_choice(chosen: str, *, starting: bool = False) -> str:
    def option(value: str, mark: str, title: str, summary: str) -> str:
        return (f'<label class="secret-choice"><input type="radio" name="level" value="{value}"' + (" checked" if value == chosen else "")
                + f'>{mark}<span><strong>{title}</strong><small>{escape(summary)}</small></span></label>')

    options = option("", render_icon("data"), "Same as its group", "Starts at the group’s level, or guarded without a group.") if starting else ""
    options += ''.join(option(level, level_mark(level), level.capitalize(), LEVEL_SUMMARIES[level]) for level in LEVELS)
    return f'<fieldset><legend>How agents may use it</legend><div class="secret-choices">{options}</div></fieldset>'


def value_fields(kind: str, entry: dict | None, *, error: str = "") -> str:
    """Inputs for the secret itself. Nothing stored is ever filled in."""
    primary, stored = KINDS[kind][0], entry["fields"] if entry else []
    keep = "Leave empty to keep the stored one." if entry else ""
    warning = f'<p class="secret-error" role="alert">{escape(error)}.</p>' if error else ""
    if primary == "password":
        content = '<div class="secret-typed">' + hidden_field("password", "Password", hint=keep, complete="new-password") + '</div>'
    else:
        content = (f'<div class="secret-typed secret-fields">{area(primary, FIELD_LABELS[primary], keep)}'
                   '<label>Or choose a file<input type="file" name="file"></label></div>')
    content = warning + content + checkbox("generate", "Generate an SSH key instead" if primary == "private_key" else "Generate a random one instead")
    extra = ""
    for name in KINDS[kind][1:]:
        hint = "Agents receive the current code, never this seed." if name == "totp" else "Recovery codes and the like. Agents read these only with access to the value."
        extra += hidden_field(name, FIELD_LABELS[name], hint=hint) if name == "totp" else area(name, FIELD_LABELS[name], hint)
        if name in stored:
            extra += checkbox("remove_" + name, f"Remove the stored {FIELD_LABELS[name].lower()}")
    title = "One-time codes and private notes" if "totp" in KINDS[kind] else "Private notes"
    return content + f'<details{" open" if len(stored) > 1 else ""}><summary>{title}</summary><div class="secret-fields">{extra}</div></details>'


# The use log

def event(record: dict, *, named: bool = True, times: int = 1) -> str:
    """Say what one record means. The last part explains, when there is more to know."""
    action = record["action"]
    verb, details = LOG_VERBS.get(action, action), []
    if action == "read" and record.get("field") in FIELD_LABELS and record["field"] not in {"password", "value", "private_key"}:
        verb = "read the " + {"totp": "one-time code", "notes": "private notes"}[record["field"]] + " of"
    if record.get("to"):
        details.append("by " + str(record["to"]))
    if action == "granted" and record.get("entries"):
        details.append(count(record["entries"], "secret"))
    if record.get("seconds"):
        details.append("for " + distance(record["seconds"] + 59))
    if record.get("principals"):
        details.append("as " + ", ".join(map(str, record["principals"])))
    if record.get("level"):
        details.append(f'as {record["level"]}')
    if record.get("value"):
        details.append("with a new value")
    if record.get("earlier_value"):
        details.append("with its earlier value")
    if record.get("fields"):
        details.append("changed " + ", ".join(map(str, record["fields"])))
    if record.get("why"):
        details.append(str(record["why"]))
    subject = f' <a href="{address("/log", name=record["name"])}">{escape(record["name"])}</a>' if named else " it"
    if times > 1:
        subject += f" {times} times"
    text = ", ".join(details)
    return f'<strong>{escape(record["actor"])}</strong> {escape(verb)}{subject}' + (f'<small>{escape(text[:1].upper() + text[1:])}</small>' if text else "")


def activity(records: list[dict]) -> str:
    """The latest records of one secret. Repeats in a row share a line, dated by the newest."""
    if not records:
        return '<p>Nothing recorded yet.</p>'
    rows = ""
    for _text, repeats in groupby(records, key=lambda record: event(record, named=False)):
        newest, *others = repeats
        rows += f'<li><div>{event(newest, named=False, times=1 + len(others))}</div>{when(newest["at"])}</li>'
    return f'<ul class="secret-events is-relative">{rows}</ul>'


def log_days(records: list[dict], *, named: bool = True) -> str:
    """Records under the day they belong to, newest first."""
    content, day = "", ""
    for record in records:
        at = datetime.fromtimestamp(record["at"], timezone.utc)
        if (label := f"{at.day} {at:%B %Y}") != day:
            content += ("</ul>" if day else "") + f'<h2 class="secret-day">{label}</h2><ul class="secret-events">'
            day = label
        content += f'<li><time datetime="{at.isoformat()}">{at:%H:%M}</time><div>{event(record, named=named)}</div></li>'
    return content + "</ul>" if content else '<div class="secret-empty"><p>Nothing recorded yet.</p></div>'


# Privilege reviews

def render_secret_review(plan: dict, reason: str) -> str:
    """List every secret and use that an approval covers."""
    holder = plan["parameters"]["holder"]["label"]
    rows = ''.join(f'<tr><td><strong>{escape(row["name"])}</strong>' + (f'<br><span class="secret-note">{escape(row["detail"])}</span>' if row["detail"] else "")
                   + f'</td><td>{level_badge(row["level"])}</td><td>{escape(". ".join(USE_LABELS[use] for use in row["uses"]))}</td></tr>'
                   for row in plan["secrets"])
    content = f'<p><strong>{escape(holder)}</strong> gave this reason, which nothing has checked:<br>“{escape(reason)}”</p>'
    content += ('<div class="secret-panel secret-scroll"><table class="secret-table"><thead><tr><th>Secret</th><th>Agent access</th><th>What the agent can do</th></tr></thead>'
                f'<tbody>{rows}</tbody></table></div>')
    if plan.get("omitted"):
        content += ('<p>1 strict secret in this group is not included and needs its own request.</p>' if plan["omitted"] == 1 else
                    f'<p>{plan["omitted"]} strict secrets in this group are not included and need their own requests.</p>')
    if plan["operation"] == "secret.grant":
        content += '<p>Ending access later does not undo what the agent did with it, and it can keep any value it read.</p>'
    return content


def render_secret_outcome(request: dict) -> str:
    if request["state"] == "failed":
        return f'<p class="notice">Nothing was granted: {escape((request.get("execution") or {}).get("failure") or "the broker refused it")}.</p>'
    if request["state"] == "succeeded":
        return f'<p>Done. <a href="{PREFIX}">See the secrets, who has access and how to end it</a>.</p>'
    if request["state"] == "invalidated":
        return '<p>One of these secrets changed after the request, so it no longer applies. The agent can ask again.</p>'
    return ""

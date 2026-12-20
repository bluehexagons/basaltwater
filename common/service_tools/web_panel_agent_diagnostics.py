"""On-demand readiness checks and diagnostics for the Agents page."""

from __future__ import annotations

import copy
import threading
import time
from collections.abc import Callable
from typing import Any

from common.service_tools.web_panel_agent_display import _escape, _time
from common.service_tools.web_panel_features import PanelFeatures
from lib.diagnostic_redaction import redact_diagnostic_text as _redact_log_message
from lib.agent_cli import inspect_agent_tools
from lib.agent_maintenance import inspect_agent_maintenance
from lib.agent_readiness import load_agent_readiness_record
from lib.t3code_readiness import inspect_t3code


class AgentDiagnostics:
    """Run bounded existing checks on request, without blocking form submission."""

    def __init__(self, home: str, *, features: Callable[[], PanelFeatures]) -> None:
        self.home = home
        self._features = features
        self._lock = threading.Lock()
        self._snapshot: dict[str, Any] = {"status": "not_loaded"}

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._snapshot)

    def trigger(self) -> bool:
        with self._lock:
            if self._snapshot["status"] == "running":
                return False
            self._snapshot = {"status": "running"}
        threading.Thread(target=self._collect, daemon=True, name="agent-diagnostics").start()
        return True

    def _collect(self) -> None:
        try:
            features = self._features()
            tools = inspect_agent_tools([name for name in ("codex", "claude", "opencode", "antigravity", "gh")
                                         if name in features.tools], home=self.home)
            t3 = inspect_t3code(home=self.home) if features.t3 else None
            record_error = ""
            try:
                record = load_agent_readiness_record(home=self.home)
            except RuntimeError as exc:
                record, record_error = None, str(exc)
            result = {"status": "loaded", "checked_at": time.time(), "tools": tools,
                      "t3": t3, "maintenance": inspect_agent_maintenance(home=self.home),
                      "record": record, "record_error": record_error}
        except Exception as exc:
            result = {"status": "failed", "message": f"Diagnostics failed: {type(exc).__name__}: {exc}"}
        with self._lock:
            self._snapshot = result


def _render_diagnostics(snapshot: dict[str, Any], csrf: str, *, maintenance: bool) -> str:
    if snapshot["status"] == "running":
        return '<p class="status" role="status">Checks are running. Refresh status to see results.</p>'
    form = f'''<form class="job-load" method="post" action="/actions/agent-diagnostics"><input type="hidden" name="csrf" value="{_escape(csrf)}"><button>Check agent readiness</button></form>'''
    if snapshot["status"] == "failed":
        return f'<p class="status failed" role="alert">{_escape(_redact_log_message(snapshot["message"]))}</p>' + form
    if snapshot["status"] != "loaded":
        return '<p>Check selected tools, local credentials, T3 Code and restart holds. Checks never run prompts or repair the host.</p>' + form
    cards = []
    names = {"codex": "Codex", "claude": "Claude Code", "opencode": "OpenCode",
             "antigravity": "Antigravity CLI", "gh": "GitHub CLI"}
    for tool in snapshot["tools"]:
        title = _escape(names[tool["tool"]])
        if not tool["installed"]:
            cards.append(f'''<div class="agent-panel"><div class="agent-buttons"><strong>{title}</strong>
<span class="badge warning">Not installed</span></div><p class="agent-help">Check the installation and executable path for this account.</p></div>''')
            continue
        if tool.get("credential_healthy") is False:
            credential = "Needs attention"
        elif tool["tool"] == "codex" and tool.get("credential_healthy") is True:
            credential = "Local credential check passed"
        elif tool.get("credential") is None:
            credential = "Not checked"
        else:
            credential = "File present" if tool["credential"] else "No credential file"
        cards.append(f'''<div class="agent-panel"><div class="agent-buttons"><strong>{title}</strong>
<span class="badge success">Installed</span></div><dl class="agent-runtime">
<div><dt>Version</dt><dd>{_escape(tool.get('version') or 'Unavailable')}</dd></div>
<div><dt>Credentials</dt><dd>{credential}</dd></div></dl></div>''')
    t3 = snapshot["t3"]
    if t3:
        checks = "".join(f'<div><dt>{_escape(name.replace("_", " "))}</dt><dd>{"Passed" if result is True else "Needs attention"}</dd></div>' for name, result in t3["checks"].items())
        cards.append(f'<div class="agent-panel"><strong>T3 Code</strong><p class="agent-help">{_escape(t3.get("version") or "Version unavailable")} · {_escape(t3["status"])}</p><details><summary>Readiness details</summary><dl class="agent-runtime">{checks}</dl></details></div>')
    hold = snapshot["maintenance"]
    record = snapshot["record"]
    record_note = f'Last saved readiness {_escape(record.get("recorded_at", "Unknown time"))} · boot {"current" if record.get("current_boot") is True else "previous or unknown"}' if record else _escape(_redact_log_message(snapshot["record_error"] or "No saved readiness record"))
    hold_link = '<a class="refresh-link" href="/maintenance-agent#restart-hold-heading">Manage restart hold</a>' if maintenance else ""
    cards.append(f'''<div class="agent-panel"><strong>Maintenance hold</strong><p class="agent-help">{_escape(hold["status"])}{ " · until " + _escape(hold.get("expires_at")) if hold["active"] else ""}</p>
<div class="agent-buttons">{hold_link}<a class="refresh-link" href="/jobs">Inspect scheduled jobs</a></div></div>''')
    return form + f'''<p class="agent-help">Checked {_time(snapshot["checked_at"])} · Local credential checks cannot confirm provider sign-in.</p>
<div class="grid readiness-grid">{''.join(cards)}</div><p class="agent-help">{record_note}</p>'''

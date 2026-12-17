"""Job reviews, status, output and stop controls for the approval service."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import html
import time

from lib.privilege_execution import (
    JOB_ACTIVE_STATES, JOB_FAILURES, JOB_OPERATIONS, LOG_HEAD_BYTES, LOG_TAIL_BYTES, STOP_GRACE_SECONDS,
)

JOB_STYLE = """
.approval-script{margin:0;padding:12px 12px 12px 4.5em;border:1px solid var(--line,#8798a5);border-radius:8px;
font:14px/1.45 ui-monospace,monospace;max-height:28rem;overflow:auto}
.approval-script li{margin:0;min-height:1.45em;white-space:pre-wrap}
.approval-script li::marker{color:var(--muted,#4d6070)}
.approval-script:focus-visible,.approval-log:focus-visible{outline:3px solid var(--accent,#3987ba);outline-offset:3px}
.approval-log,.approval-summary{margin:0;padding:12px;border-radius:8px;
font:14px/1.45 ui-monospace,monospace;white-space:pre-wrap;overflow-wrap:anywhere}
.approval-log{max-height:70vh;overflow:auto;background:#10202d;color:#e9f0f5}
.approval-summary{background:var(--panel,#eef2f5);color:var(--text,#172a3a)}
.approval-job-facts{display:flex;flex-wrap:wrap;gap:4px 28px}.approval-job-facts dd{font-weight:650}
.approval-nav{display:flex;flex-wrap:wrap;gap:8px 20px;align-items:center}
"""

LOG_REFRESH_SECONDS = 5
_DOWNLOAD_SECONDS = 7
_ACTIVE_JOB_STATES = {"executing", *JOB_ACTIVE_STATES}
_OVERDUE_NOTICE = '<p class="notice">The broker is still waiting for a result past the expected finish time.</p>'


def _escape(value: object) -> str:
    return html.escape(str(value), quote=True)


def _time(value: object) -> str:
    if type(value) not in {int, float}:
        return "Unavailable"
    try:
        return datetime.fromtimestamp(value, timezone.utc).strftime("%d %b %Y, %H:%M:%S UTC")
    except (ValueError, OSError, OverflowError):
        return "Unavailable"


def duration(seconds: float) -> str:
    seconds = max(0, round(seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours} h {minutes} min"
    return f"{minutes} min {seconds} s" if minutes else f"{seconds} s"


def _size(count: object) -> str:
    if type(count) is not int:
        return "Unavailable"
    for unit, scale in (("MiB", 1 << 20), ("KiB", 1 << 10)):
        if count >= scale:
            return f"{count / scale:.1f} {unit}"
    return f"{count} bytes"


def failure_label(failure: object) -> str:
    return JOB_FAILURES.get(failure, str(failure)) if failure else "Completed"


def _facts(rows: list[tuple[str, str]]) -> str:
    return '<dl class="approval-job-facts">' + ''.join(
        f'<div><dt>{_escape(label)}</dt><dd>{_escape(value)}</dd></div>' for label, value in rows) + '</dl>'


def render_job_review(plan: dict) -> str:
    """Show the exact job, its limits and who may read its output."""
    parameters = plan["parameters"]
    shared = parameters.get("output", "private") == "requester"
    content = ""
    if plan["operation"] == "script.run":
        script = parameters["script"]
        lines = script.split("\n")
        if len(lines) > 1 and lines[-1] == "":
            lines.pop()
        encoded = script.encode("utf-8")
        content += '<h3>Exact script</h3>' + _facts([
            ("Interpreter", parameters["interpreter"]),
            ("Size", f'{len(lines)} line{"s" if len(lines) != 1 else ""}, {_size(len(encoded))}'),
            ("SHA-256", hashlib.sha256(encoded).hexdigest())])
        content += ('<ol class="approval-script" tabindex="0" aria-label="Exact script source">'
                    + ''.join(f'<li>{_escape(line)}</li>' for line in lines) + '</ol>')
    content += _facts([("Runtime limit", duration(plan["runtime_seconds"])),
                       ("Output", "Shared with the requesting account" if shared else "Approval pages only")])
    content += ('<p class="muted">Runs from / as root with a minimal environment, no input, a 1 GiB memory limit and '
                f'128 tasks. Stopping sends SIGTERM to the job, then SIGKILL after {STOP_GRACE_SECONDS} seconds. '
                'The job may report progress by writing to the file named in $BASALTWATER_STATUS_FILE.</p>')
    return content


def stop_form(request_id: str, token: str) -> str:
    return (f'<form class="approval-buttons" method="post" action="/requests/{request_id}/stop">'
            f'<input type="hidden" name="csrf" value="{_escape(token)}">'
            '<button name="stop" value="1">Stop job</button></form>')


def render_job_status(request: dict, stop_token: str) -> str:
    """Summarize a supervised job: progress, outcome, output and controls."""
    plan, state, execution = request["plan"], request["state"], request.get("execution")
    if plan["operation"] not in JOB_OPERATIONS or not isinstance(execution, dict):
        return ""
    job = execution.get("job") if isinstance(execution.get("job"), dict) else {}
    started, finished = job.get("started"), job.get("finished")
    rows = [("Started", _time(started))]
    if state in _ACTIVE_JOB_STATES and type(started) in {int, float}:
        rows.append(("Elapsed", f'{duration(time.time() - started)} of {duration(plan["runtime_seconds"])}'))
    elif type(started) in {int, float} and type(finished) in {int, float}:
        rows.extend((("Finished", _time(finished)), ("Duration", duration(finished - started))))
    if state not in _ACTIVE_JOB_STATES:
        rows.append(("Exit code", "None" if execution.get("exit_code") is None else str(execution["exit_code"])))
        rows.append(("Result", failure_label(execution.get("failure"))))
    if type(job.get("log_bytes")) is int:
        rows.append(("Logged output", _size(job["log_bytes"]) + (" (middle omitted)" if job.get("log_truncated") else "")))
    content = '<h3>Job</h3>' + _facts(rows)
    if state == "stopping":
        content += f'<p class="notice">Stop requested. The job gets up to {STOP_GRACE_SECONDS} seconds to exit before it is killed.</p>'
    if job.get("result_overdue"):
        content += _OVERDUE_NOTICE
    if job.get("log_incomplete"):
        content += '<p class="notice">Some output could not be written to the log.</p>'
    if job.get("summary"):
        content += '<h3>Latest status</h3><pre class="approval-summary">' + _escape(job["summary"]) + '</pre>'
    identifier = request["id"]
    content += (f'<p class="approval-nav"><a href="/requests/{identifier}/log">View output</a>'
                f'<a href="/requests/{identifier}/log.txt" download>Download log</a></p>')
    if state == "running":
        content += stop_form(identifier, stop_token)
    return content


def parse_log_query(query: str) -> dict:
    """Accept latest output, a starting offset, or the bytes before a page."""
    if not query:
        return {"offset": None}
    name, separator, value = query.partition("=")
    if name not in {"offset", "before"} or not separator or not value.isascii() or not value.isdigit() or len(value) > 10:
        raise ValueError("Invalid log position")
    return {"offset": int(value)} if name == "offset" else {"offset": None, "end": int(value)}


def render_log(request_id: str, chunk: dict, stop_token: str, *, follow: bool) -> str:
    """Render one chunk with paging links; the latest view refreshes while the job runs."""
    state, offset, next_offset, size = chunk["state"], chunk["offset"], chunk["next_offset"], chunk["size"]
    content = (f'<p class="approval-nav"><a href="/requests/{request_id}">Request details</a>'
               f'<a href="/requests/{request_id}/log.txt" download>Download log</a></p>')
    content += f'<p class="approval-state" role="status"><strong>Status: {_escape(state)}</strong></p>'
    if chunk.get("result_overdue"):
        content += _OVERDUE_NOTICE
    if not chunk["available"]:
        content += '<p class="notice">No output is stored. The job did not start, or retention removed its log.</p>'
    elif not size:
        content += '<p>No output has been written yet.</p>'
    else:
        content += f'<p class="muted">Showing bytes {offset:,}–{next_offset:,} of {size:,}.</p>'
    if state in _ACTIVE_JOB_STATES and size >= LOG_HEAD_BYTES:
        content += '<p class="notice">The live log reached its limit. The job will save its most recent output when it finishes.</p>'
    if chunk["truncated"]:
        content += (f'<p class="notice">Output exceeded the log limit. The log keeps the first {_size(LOG_HEAD_BYTES)} '
                    f'and the last {_size(LOG_TAIL_BYTES)}; a marker shows where output was omitted.</p>')
    if chunk["incomplete"]:
        content += '<p class="notice">Some output could not be written to the log.</p>'
    if chunk.get("summary"):
        content += '<h3>Latest status</h3><pre class="approval-summary">' + _escape(chunk["summary"]) + '</pre>'
    if chunk["data"]:
        content += '<pre class="approval-log" tabindex="0" aria-label="Job output">' + _escape(chunk["data"]) + '</pre>'
    links = []
    if offset > 0:
        links.append(f'<a href="/requests/{request_id}/log?offset=0">Beginning</a>')
        links.append(f'<a href="/requests/{request_id}/log?before={offset}">Earlier output</a>')
    if next_offset < size:
        links.append(f'<a href="/requests/{request_id}/log?offset={next_offset}">Later output</a>')
    running = state in _ACTIVE_JOB_STATES
    if not follow or running:
        links.append(f'<a href="/requests/{request_id}/log">{"Latest output" if not follow else "Refresh now"}</a>')
    if links:
        content += '<p class="approval-nav">' + ''.join(links) + '</p>'
    if follow and running:
        content += f'<p class="muted">This view refreshes every {LOG_REFRESH_SECONDS} seconds while the job runs.</p>'
    if state == "running":
        content += stop_form(request_id, stop_token)
    return content


def collect_log(exchange, request_id: str) -> str:
    """Read a display-safe snapshot bounded by the size in the first reply."""
    deadline = time.monotonic() + _DOWNLOAD_SECONDS
    chunk = exchange({"action": "log", "id": request_id, "offset": 0})
    parts, end = [chunk["data"]], chunk["size"]
    while chunk["next_offset"] < end:
        position = chunk["next_offset"]
        if time.monotonic() >= deadline:
            parts.append("\n[basaltwater: the download timed out. Read the remaining output in the log viewer.]\n")
            break
        try:
            chunk = exchange({"action": "log", "id": request_id, "offset": position, "end": end})
        except OSError:
            parts.append("\n[basaltwater: the broker stopped responding. Check the log viewer for remaining output.]\n")
            break
        if chunk["next_offset"] <= position:
            parts.append("\n[basaltwater: the download is incomplete. Check the log viewer for remaining output.]\n")
            break
        parts.append(chunk["data"])
    return "".join(parts)

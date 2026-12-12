"""Explicitly loaded runner state and one-time pending registration form."""

from __future__ import annotations

import html
import os
import re
import threading
from collections.abc import Iterable
from dataclasses import dataclass, field

from common.service_tools.web_panel_diagnostics import _bounded_command
from common.service_tools.web_panel_jobs import parse_job_query
from common.service_tools.web_panel_refresh import render_log_time
from common.service_tools.web_panel_templates import (
    BRAND_NETWORK, INSPECTION_STYLE, NavigationItem, inspection_header, render_document,
)
from lib.atomic_io import read_json_file
from lib.github_runner_config import (
    APP, CREDENTIAL_FILES, EVENTS, HOOK_DIR, MAX_OUTCOMES, OUTCOMES, POLICY, SERVICE,
    installed_instances, runner_paths, validate_policy,
)
from lib.github_runner_registration import ENDPOINT
from lib.validators import validate_github_login


_COLLECTOR = threading.BoundedSemaphore(1)
STYLE = """
.runner {background:var(--panel);border:1px solid var(--divider);border-radius:12px;padding:18px 20px;
  font-size:.9375rem;scroll-margin-top:16px}
.runner:target,.runner-registration:target {outline:2px solid var(--accent);outline-offset:3px}
.runner .section-heading {flex-wrap:wrap;gap:8px 16px}
.runner .job-facts {gap:10px 18px;margin:16px 0;grid-template-columns:repeat(auto-fit,minmax(min(100%,14rem),1fr))}
.runner dd {font-weight:650;margin-top:2px}
.runner h3 {margin:0}
.runner > details {border-top:1px solid var(--divider);margin-top:0}
.runner summary {font-size:.9rem;font-weight:650}
.runner-registration {scroll-margin-top:20px;background:var(--bg);padding:16px;border-radius:8px;margin:0 0 14px}
.runner-registration p {margin:6px 0}
.runner-registration details {margin:0}
.runner-registration form {display:flex;align-items:end;flex-wrap:wrap;padding:0;border:none;background:transparent;margin:10px 0}
.runner-registration label {flex:1 1 16rem}
.runner-registration input {min-width:0;font-weight:400}
.runner-registration form div {max-width:100%}
.runner-history li {display:flex;align-items:baseline;flex-wrap:wrap;gap:6px 14px;
  border-top:1px solid var(--divider);padding:12px 0;font-size:.875rem}
.runner-history time {color:var(--muted);margin-left:auto;font-size:.8125rem}
.runner-history li > * {max-width:100%}
.runner-history .badge {min-width:min(6rem,100%);text-align:center}
.runner-history code {font-size:.8125rem}
@media(max-width:560px) {
 .runner,.runner-registration {padding:12px}
 .runner-history time {width:100%}
 .runner-registration form div {width:100%}
}
"""


@dataclass
class RunnerSnapshot:
    policy: dict = field(default_factory=dict)
    service: dict = field(default_factory=dict)
    outcomes: list[dict] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    recovery_required: bool = False
    instances: list[RunnerSnapshot] = field(default_factory=list)


def parse_runner_query(raw: str) -> bool:
    return parse_job_query(raw)


def _outcome(value: object) -> dict:
    if not isinstance(value, dict) or type(value.get("allowed")) is not bool:
        raise ValueError("Invalid outcome")
    for name, pattern in (("time", r"[0-9T:+.Z-]{1,40}"), ("reason", r"[a-z-]{1,64}"), ("run_id", r"[0-9]{0,20}")):
        if not isinstance(value.get(name), str) or not re.fullmatch(pattern, value[name]):
            raise ValueError("Invalid outcome")
    identity = value.get("identity")
    if not isinstance(identity, str) or (identity and not validate_github_login(identity)):
        raise ValueError("Invalid outcome identity")
    if value.get("event") not in (*EVENTS, "unsupported"):
        raise ValueError("Invalid outcome event")
    return {name: value[name] for name in ("time", "allowed", "reason", "identity", "event", "run_id")}


def _collect_runner(instance: str = "") -> RunnerSnapshot:
    paths = runner_paths(instance)
    policy_path, application = (paths.policy, paths.app) if instance else (POLICY, APP)
    service, history = (paths.service, paths.outcomes) if instance else (SERVICE, OUTCOMES)
    result = RunnerSnapshot()
    try:
        result.policy = validate_policy(read_json_file(policy_path, max_bytes=16 * 1024))
        if result.policy["registration"] == "pending" and any(os.path.lexists(application + "/" + name) for name in CREDENTIAL_FILES):
            result.recovery_required = True
            result.issues.append("Partial registration requires another setup run before retrying.")
    except (OSError, ValueError, TypeError):
        result.issues.append("Runner policy is unavailable or invalid.")
    output, issue = _bounded_command([
        "systemctl", "show", service, "--no-pager",
        "--property=LoadState,ActiveState,SubState,UnitFileState,Result",
    ])
    if issue:
        result.issues.append(issue)
    fields = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    result.service = {name: fields.get(name, "unavailable")[:80]
                      for name in ("LoadState", "ActiveState", "SubState", "UnitFileState", "Result")}
    try:
        outcomes = read_json_file(history, max_bytes=64 * 1024)
        if not isinstance(outcomes, list) or len(outcomes) > MAX_OUTCOMES:
            raise ValueError("Invalid outcomes")
        result.outcomes = [_outcome(row) for row in reversed(outcomes)]
    except FileNotFoundError:
        result.issues.append("No gate outcomes recorded yet.")
    except (OSError, ValueError, TypeError):
        result.issues.append("Gate outcomes are unavailable or invalid.")
    return result


def collect_runner_status() -> RunnerSnapshot:
    result = RunnerSnapshot()
    if not _COLLECTOR.acquire(blocking=False):
        result.issues.append("A runner inspection is running. Try again shortly.")
        return result
    try:
        result = _collect_runner()
        try:
            result.instances = [_collect_runner(instance) for instance in installed_instances(HOOK_DIR)]
        except (OSError, ValueError, TypeError):
            result.issues.append("Additional runner registrations are unavailable.")
        return result
    finally:
        _COLLECTOR.release()


def _registration_form(policy: dict, csrf: str, secure: bool) -> str:
    if policy.get("registration") != "pending" or not policy.get("enabled", True):
        return ""
    organization = policy.get("organization")
    target = organization or policy["repository"]
    settings = (f"https://github.com/organizations/{organization}/settings/actions/runners/new" if organization else
                f"https://github.com/{target}/settings/actions/runners/new")
    scope = f"orgs/{organization}" if organization else f"repos/{target}"
    instructions = f'''<section class="runner-registration" aria-labelledby="registration-heading" id="registration" tabindex="-1"><h3 id="registration-heading">Register this runner</h3>
<p>Open <a class="inline-link" href="{html.escape(settings, quote=True)}">GitHub runner settings for {html.escape(target)}</a>
and copy the value after <code>--token</code>. It expires after one hour.</p>
<details><summary>Get a token with GitHub CLI instead</summary>
<p>Run on a computer signed into GitHub with permission to manage these runners:</p>
<pre><code>gh api --hostname github.com --method POST {html.escape(scope)}/actions/runners/registration-token --jq .token</code></pre>
<p>To register during setup, add <code>--ci-register-with-gh</code> or
<code>--ci-registration-token-file PATH</code> to your setup command.</p></details>'''
    if organization:
        instructions += '<p>Choose allowed private repositories in GitHub’s runner group settings.</p>'
    if not secure or not csrf:
        return instructions + '<p>Open this panel over HTTPS to submit a token, or register through setup with <code>--ci-registration-token-file</code>.</p></section>'
    return instructions + f'''<form class="diagnostic-filters" method="post" action="{ENDPOINT}" autocomplete="off">
<input type="hidden" name="csrf" value="{html.escape(csrf, quote=True)}">
<label>One-time registration token<input type="password" name="token" required minlength="20" maxlength="4096" aria-describedby="registration-help"
pattern="[A-Za-z0-9_\\-]{{20,4096}}" autocomplete="off" spellcheck="false" autocapitalize="none"></label>
<div><button type="submit">Register runner</button></div></form>
<p class="inspection-note" id="registration-help">Registration can take a few minutes. If interrupted, refresh status before retrying.</p></section>'''


def render_runner_page(load: bool, style: str, host: str, *, navigation: Iterable[NavigationItem],
                       csrf: str = "", secure: bool = False, error: str = "") -> str:
    content = (f'<div class="empty-art">{BRAND_NETWORK}<p>Load runner status to check registration, '
               'local services and recent gate outcomes.</p></div>')
    if load:
        snapshot = collect_runner_status()
        snapshots = [snapshot, *snapshot.instances]
        pending = next((item for item in snapshots if item.policy.get("registration") == "pending"
                        and item.policy.get("enabled", True)), None)
        links = []
        if pending and not pending.recovery_required:
            links.append(f'<a href="#registration">Register {html.escape(_target(pending))}</a>')
        if len(snapshots) > 1:
            links.extend(f'<a href="#runner-{index}">{html.escape(_target(item))}</a>'
                         for index, item in enumerate(snapshots) if item is not pending or item.recovery_required)
        content = ('<p class="inspection-note">One workflow job runs at a time on this host. '
                   'Confirm online status in GitHub’s runner settings. Change allowed users through setup.</p>')
        if links:
            content += f'<nav class="catalog-nav" aria-label="Runner destinations"><strong>Runner destinations</strong>{"".join(links)}</nav>'
        for index, item in enumerate(snapshots):
            content += _render_snapshot(item, csrf, secure, item is pending, index)
    if error:
        content = '<p class="status failed" role="alert" tabindex="-1" autofocus>' + html.escape(error) + '</p>' + content
    return render_document(
        client="enhance" if load else "static",
        title=f"GitHub runner · {host}", style=style + INSPECTION_STYLE + STYLE,
        header=inspection_header("GitHub runner", "Self-hosted workflow runners", host, "/github-runner",
                                 "Refresh runner status" if load else "Load runner status"),
        content=content,
        navigation=navigation,
        footer='<footer><a href="#inspection">↑ Back to runner status</a><a href="/">Back to dashboard</a><span>Loaded on request · no automatic refresh</span></footer>',
    )


def _target(snapshot: RunnerSnapshot) -> str:
    return snapshot.policy.get("organization") or snapshot.policy.get("repository", "Runner policy unavailable")


def _facts(facts: dict[str, str]) -> str:
    return '<dl class="job-facts">' + "".join(
        f'<div><dt>{html.escape(label)}</dt><dd>{html.escape(value)}</dd></div>' for label, value in facts.items()
    ) + '</dl>'


def _render_snapshot(snapshot: RunnerSnapshot, csrf: str, secure: bool, register: bool, index: int) -> str:
    policy = snapshot.policy
    state, tone = {"pending": ("Pending registration", "warning"), "registered": ("Registered", "success")}.get(
        policy.get("registration"), ("Registration unavailable", "warning"))
    if snapshot.recovery_required:
        state, tone = "Recovery required", "error"
    elif not policy.get("enabled", True):
        state, tone = "Removed from setup (disabled)", "warning"
    content = (f'<section class="runner" id="runner-{index}" aria-labelledby="target-{index}" tabindex="-1">'
               f'<div class="section-heading"><h2 id="target-{index}">{html.escape(_target(snapshot))}</h2>'
               f'<span class="badge {tone}">{state}</span></div>')
    content += "".join('<p class="audit-issues" role="status">' + html.escape(issue) + '</p>' for issue in snapshot.issues)
    content += _facts({
        "Local service": snapshot.service.get("ActiveState", "Unavailable"),
        "Service detail": snapshot.service.get("SubState", "Unavailable"),
        "Start at boot": snapshot.service.get("UnitFileState", "Unavailable"),
        "Last service result": snapshot.service.get("Result", "Unavailable"),
    })
    if register and not snapshot.recovery_required:
        content += _registration_form(snapshot.policy, csrf, secure)
    elif not snapshot.recovery_required and policy.get("registration") == "pending" and policy.get("enabled", True):
        content += '<p>Complete the earlier pending registration first, then refresh status.</p>'
    if policy:
        content += '<details><summary>Configuration and allowed users</summary>' + _facts({
            "Scope": "Organization" if policy.get("organization") else "Repository",
            "Runner group": policy.get("runner_group") or "Default",
            "Runner version": policy.get("runner_version", "Unavailable"),
            "Labels": ", ".join(["self-hosted", "Linux", "X64", *policy.get("labels", [])]),
            "Allowed users (read-only)": ", ".join(policy.get("allowed_users", [])) or "Unavailable",
            "Configuration": "Enabled" if policy.get("enabled", True) else "Removed from setup (disabled)",
        }) + '</details>'
    if snapshot.outcomes:
        denied = sum(not row["allowed"] for row in snapshot.outcomes)
        content += (f'<details class="runner-history"><summary>Recent gate outcomes · {len(snapshot.outcomes)} reported · {denied} denied</summary>'
                    '<p class="inspection-note">Up to 100 decisions, newest first. The runner reports these directly. '
                    'They are not an independent audit log.</p><ol class="event-list">')
        for row in snapshot.outcomes:
            badge = '<span class="badge success">Allowed</span>' if row["allowed"] else '<span class="badge error">Denied</span>'
            content += (f'<li>{badge}<strong>{html.escape(row["identity"] or "Unknown identity")}</strong>'
                        f'<span>{html.escape(row["event"])} · Run {html.escape(row["run_id"] or "unknown")}</span>'
                        f'<code>{html.escape(row["reason"])}</code>{render_log_time(row["time"], compact=True)}</li>')
        content += '</ol></details>'
    elif not snapshot.issues:
        content += '<p class="inspection-note">No gate outcomes to display.</p>'
    return content + '</section>'

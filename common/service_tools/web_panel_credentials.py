"""Account-scoped Git and credential settings for the authenticated panel."""

from __future__ import annotations

import html
import shlex
import urllib.parse

from common.service_tools.web_panel_diagnostics import _redact_log_message
from common.service_tools.web_panel_templates import render_document, render_heading
from lib.agent_github import ACTIVE_LOGIN


GITHUB_LOGIN_ACTION = "/actions/credentials/github-login"
GITHUB_CANCEL_ACTION = "/actions/credentials/github-cancel"
GITHUB_LOGIN_STATUS = "/credentials/github-status"
GITHUB_REPOSITORIES = "/publishing/github-repositories"

_STYLE = """
.account-section { padding:16px 18px; border:1px solid var(--line); border-left:3px solid var(--sea);
  border-radius:10px; background:var(--panel); }
.account-section h2 { margin-bottom:8px; }
.account-section p { margin:8px 0; color:var(--muted); font-size:.85rem; }
.account-form { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:12px; margin-top:14px; }
.account-form label { font-size:.85rem; font-weight:650; }
.account-form input { display:block; width:100%; min-height:44px; padding:8px 10px; margin-top:5px;
  border:1px solid var(--line); border-radius:7px; background:var(--bg); color:var(--text); font:inherit; }
.account-form .account-wide { grid-column:1/-1; }
.account-actions { display:flex; flex-wrap:wrap; align-items:center; gap:12px; margin-top:12px; }
.account-actions p { flex:1; min-width:min(100%,240px); }
.account-secondary { background:var(--sea-soft); color:var(--sea); }
.account-section button { min-height:44px; }
.account-note { margin:14px 0; }
@media(max-width:650px) { .account-form { grid-template-columns:minmax(0,1fr); }
  .account-section { padding:14px; } .account-actions { align-items:stretch; } }
"""
_MESSAGES = {
    "identity": "Git commit name and email saved for this VM account.",
    "github": "GitHub token saved and Git HTTPS authentication configured. Provider access has not been tested.",
    "removed": "The stored github.com entry was removed. Revoke the token at GitHub if it should no longer be usable.",
}


def parse_credentials_query(raw: str) -> dict[str, str]:
    if len(raw) > 64:
        raise ValueError("Invalid account settings query")
    query = urllib.parse.parse_qs(raw, keep_blank_values=True, max_num_fields=1)
    if not query:
        return {}
    if set(query) != {"saved"} or len(query["saved"]) != 1 or query["saved"][0] not in _MESSAGES:
        raise ValueError("Invalid account settings query")
    return {"saved": query["saved"][0]}


def _github_account_label(snapshot: dict) -> str:
    if snapshot.get("github_error"):
        return "Saved GitHub login could not be checked"
    if user := snapshot.get("github_user"):
        return "Saved account · " + str(user)
    return "Saved token" if snapshot["github_present"] else "No saved GitHub login"


def render_github_login(state) -> str:
    phase, code = state.git_settings.github_login.snapshot()
    active = phase in ACTIVE_LOGIN
    csrf = f'<input type="hidden" name="csrf" value="{html.escape(state.csrf_token, quote=True)}">'
    messages = {
        "waiting": "Requesting a one-time code from GitHub…",
        "authorize": "Enter this one-time code on GitHub to connect your account to this VM.",
        "cancelling": "Cancelling GitHub sign-in…",
        "cancelled": "GitHub sign-in cancelled.",
        "complete": "GitHub sign-in complete. Publishing will use this account.",
        "expired": "The GitHub sign-in timed out. Start again for a new code.",
        "failed": "GitHub sign-in could not finish. Check the VM’s connection and try again.",
    }
    message = f'<p role="status">{messages[phase]}</p>' if phase in messages else ""
    if phase == "authorize":
        message += (f'<p>One-time code <strong><code data-github-device-code>{html.escape(code)}</code></strong></p>'
                    '<p><a href="https://github.com/login/device" target="_blank" rel="noopener noreferrer">Open GitHub to authorize</a> '
                    '<button class="account-secondary" type="button" data-github-copy-code hidden>Copy code</button> '
                    '<span data-github-copy-status role="status"></span></p>')
    button = ""
    if phase != "cancelling":
        action = GITHUB_CANCEL_ACTION if active else GITHUB_LOGIN_ACTION
        label = "Cancel sign-in" if active else "Sign in to GitHub"
        button = (f'<form method="post" action="{action}">{csrf}'
                  f'<div class="account-actions"><button type="submit">{label}</button></div></form>')
    saved = ""
    if phase == "complete":
        label = html.escape(_github_account_label(state.git_settings.github_snapshot()), quote=True)
        saved = f' data-github-saved-account="{label}"'
    return f'<div data-github-login-state="{"running" if active else "ready"}"{saved}>{message}{button}</div>'


def render_credentials(state, page_style: str, query: dict[str, str], *, error: str = "",
                       error_heading: str = "Settings could not be saved", github_sign_in: bool = False) -> str:
    features = state.features()
    agent_tools = features.tools & {"codex", "claude", "opencode"}
    snapshot = state.git_settings.snapshot()
    escape = html.escape
    csrf = f'<input type="hidden" name="csrf" value="{escape(state.csrf_token, quote=True)}">'
    username = escape(state.manifest["username"])
    host = escape(state.manifest["host"])
    status = ""
    if error:
        status = f'<aside class="status failed" role="alert"><strong>{escape(error_heading)}</strong><p>{escape(error)}</p></aside>'
    elif query.get("saved") in _MESSAGES:
        status = f'<aside class="status complete" role="status"><p>{_MESSAGES[query["saved"]]}</p></aside>'
    header = f'''<header><p class="eyebrow">Basaltwater web panel</p><h1>Git &amp; credentials</h1>
<p class="lede">Commit identity and GitHub access for <strong>{username}</strong> on <code>{host}</code>.</p></header>'''
    content = status
    if not snapshot["available"]:
        content += '<p class="empty">Account editing requires a panel running as the non-root setup user with an owned home. Root-profile panels use a dedicated service account; configure Git and credentials through the controller for the intended user.</p>'
    else:
        name = escape(_redact_log_message(str(snapshot["name"])), quote=True)
        email = escape(_redact_log_message(str(snapshot["email"])), quote=True)
        git_error = f'<p role="status">{escape(str(snapshot["git_error"]))}</p>' if snapshot["git_error"] else ""
        github_error = f'<p role="status">{escape(str(snapshot["github_error"]))}</p>' if snapshot["github_error"] else ""
        github_status = escape(_github_account_label(snapshot))
        identity_status = "Commit identity could not be checked" if git_error else (
            "Ready to commit" if snapshot["name"] and snapshot["email"] else "Commit identity is optional for publishing")
        disabled = ' disabled aria-describedby="github-transport-help"' if not state.credential_transport_available() else ""
        transport_help = (
            '<p id="github-transport-help">Token changes require this panel over HTTPS. Add <code>--ssl</code> through setup, or configure the account’s GitHub CLI over SSH.</p>'
            if disabled else '<p id="github-transport-help">Tokens are written privately on this VM and are never displayed after submission.</p>'
        )
        content += '<nav class="catalog-nav" aria-label="Account settings"><a href="#git-identity">Commit identity</a>'
        if "gh" in features.tools:
            content += '<a href="#github-token">GitHub access</a>'
        if agent_tools:
            content += '<a href="#provider-sign-in">Agent sign-in</a>'
        content += '</nav>'
        content += f'''
<section class="account-section" id="git-identity" aria-labelledby="git-identity-heading">
{render_heading("Commit identity", "agents", heading_id="git-identity-heading")}
<p><strong>{identity_status}</strong> · used when creating commits on this VM.</p>{git_error}
<form class="account-form" method="post" action="/actions/credentials/identity">{csrf}
<label>Author name<input name="name" value="{name}" maxlength="256" autocomplete="name" required></label>
<label>Author email<input name="email" type="email" value="{email}" maxlength="320" autocomplete="email" required></label>
<div class="account-wide account-actions"><button type="submit">Save commit identity</button><p>Applies to new commits across this account. Repository settings can override these values.</p></div></form>
<details><summary>Controller defaults and per-VM overrides</summary>
<p>Setup fills missing name and email from the controller even without a GitHub credential transfer. Existing VM values are retained.</p>
<pre><code>basaltw patch HOST USER --git-name 'Author Name' --git-email author@example.net</code></pre>
<p>Explicit controller overrides are saved per VM and reapplied on setup reruns. Panel edits affect this VM immediately; update an explicit controller override too if you want the edit retained on future reruns.</p></details></section>'''
        if "gh" in features.tools:
            readiness = '<a href="/agents">Agent readiness</a> provides additional diagnostics.' if features.agents else ""
            login_controls = '<p>Open this panel over authenticated HTTPS to sign in from your browser.</p>'
            if github_sign_in:
                login_controls = render_github_login(state)
                if 'data-github-login-state="running"' in login_controls:
                    login_controls = (f'<div data-github-login="{GITHUB_LOGIN_STATUS}">{login_controls}'
                                      '<p data-github-login-error role="status"></p>'
                                      '<noscript><p><a href="/credentials#github-token">Refresh sign-in status</a></p></noscript></div>')
            content += f'''<section class="account-section" id="github-token" aria-labelledby="github-token-heading">
{render_heading("GitHub access", "access", heading_id="github-token-heading")}
<p><strong data-github-account-label>{github_status}</strong> · github.com · provider acceptance and repository permissions have not been checked.</p>{github_error}
<p>Publishing uses this VM’s saved GitHub CLI login when available.</p>
{login_controls}
<details><summary>Advanced GitHub credential settings</summary>
<p>Use a fine-grained token limited to the repositories this VM needs. Contents read permits cloning; Contents write permits pushing. Other GitHub operations may need more permissions.</p>
<form class="account-form" method="post" action="/actions/credentials/github" autocomplete="off">{csrf}
<label class="account-wide">New GitHub access token<input name="token" type="password" maxlength="8192" autocomplete="new-password" spellcheck="false" required{disabled}></label>
<div class="account-wide account-actions"><button type="submit"{disabled}>Save or replace token</button><p>Replaces the stored github.com entry for this account and configures Git to use GitHub CLI. Other hosts are retained.</p></div></form>
{transport_help}
<details><summary>Remove stored GitHub access</summary><p>This removes the github.com entry from this VM's credential file. Credentials in a keyring or environment remain separate. It does not revoke the token at GitHub.</p>
<form method="post" action="/actions/credentials/github-remove">{csrf}
<label><input name="confirmation" type="checkbox" value="remove" required> Remove the stored github.com entry</label>
<div class="account-actions"><button class="account-secondary" type="submit"{disabled}>Remove stored entry</button></div></form></details>
<p>Inspect authenticated access from the VM with <code>gh auth status --hostname github.com</code>, then test the intended repository. {readiness}</p></details></section>'''
    login = shlex.join(["basaltw", "agent", "auth", "login", state.manifest["host"], state.manifest["username"]])
    if agent_tools:
        codex_login = f'<p>Codex subscription sessions belong to each VM. From the controller, start a device login and authorize its code in your browser:</p><pre><code>{escape(login)}</code></pre>' if "codex" in agent_tools else ""
        other_login = '<p>Claude Code and OpenCode use their own sign-in flows or explicit credential file imports through <code>basaltw agent auth set</code>.</p>' if agent_tools & {"claude", "opencode"} else ""
        content += f'''<section class="account-section" id="provider-sign-in" aria-labelledby="provider-sign-in-heading">
{render_heading("Agent sign-in", "agent-tools", heading_id="provider-sign-in-heading")}
{codex_login}{other_login}
<a class="refresh-link" href="/agents">View tool credentials and readiness</a></section>'''
    footer = '<footer><a href="/">Back to dashboard</a><span>Settings apply to this VM account</span></footer>'
    return render_document(title="Git & credentials", style=page_style + _STYLE, header=header, content=content,
                           navigation=state.navigation("credentials"), footer=footer)

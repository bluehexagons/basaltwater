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
GITHUB_CHECK_ACTION = "/actions/credentials/github-check"
GITHUB_LOGIN_STATUS = "/credentials/github-status"
GITHUB_REPOSITORIES = "/publishing/github-repositories"
GITHUB_SIGN_IN_LINK = ('<a href="/credentials#github-token" target="_blank" rel="noopener noreferrer">'
                       'Open GitHub sign-in (new tab)</a>')

_STYLE = """
.account-section { padding:16px 18px; border:1px solid var(--line); border-left:3px solid var(--sea);
  border-radius:10px; background:var(--panel); }
.account-section h2 { margin-bottom:8px; }
.account-section > details:first-child { margin-top:0; }
.account-section > details:first-child > summary { font-size:1.05rem; font-weight:700; }
.account-section .status { margin:8px 0; }
.account-section .status:focus { outline:3px solid var(--accent); outline-offset:2px; }
.account-section p { margin:8px 0; color:var(--muted); font-size:.85rem; }
.account-form { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:12px; margin-top:14px; }
.account-form label { font-size:.85rem; font-weight:650; }
.account-form input { display:block; width:100%; min-height:44px; padding:8px 10px; margin-top:5px;
  border:1px solid var(--line); border-radius:7px; background:var(--bg); color:var(--text); font:inherit; }
.account-form .account-wide { grid-column:1/-1; }
.account-actions { display:flex; flex-wrap:wrap; align-items:center; gap:12px; margin-top:12px; }
.account-actions p { flex:1; min-width:min(100%,240px); }
.account-section + .account-section { margin-top:16px; }
.account-secondary { background:var(--sea-soft); color:var(--sea); }
.account-section button { min-height:44px; }
.account-note { margin:14px 0; }
@media(max-width:650px) { .account-form { grid-template-columns:minmax(0,1fr); }
  .account-section { padding:14px; } .account-actions { align-items:stretch; } }
"""
_MESSAGES = {
    "identity": "Git commit name and email saved for this VM account.",
    "github": "GitHub token saved. Check GitHub access to verify it.",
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
        return "Saved account " + str(user)
    return "Saved token" if snapshot.get("github_present") else "GitHub sign-in is optional for public releases"


def render_github_login(state, snapshot: dict | None = None) -> str:
    phase, detail = state.git_settings.github_login.snapshot()
    active = phase in ACTIVE_LOGIN
    csrf = f'<input type="hidden" name="csrf" value="{html.escape(state.csrf_token, quote=True)}">'
    messages = {
        "waiting": "Requesting a one-time code from GitHub…",
        "authorize": "Copy this code, then open GitHub and enter it there.",
        "cancelling": "Cancelling GitHub sign-in…",
        "verifying": "Checking GitHub access for publishing…",
        "cancelled": "GitHub sign-in cancelled.",
        "complete": f"GitHub accepted the VM’s login for <strong>{html.escape(detail)}</strong>. Try your repository or release again.",
        "rejected": "The VM needs a fresh GitHub login. Reconnect GitHub to continue.",
        "unavailable": html.escape(detail) if detail else "Could not check GitHub access. Try again in a moment.",
        "expired": "The GitHub sign-in timed out. Start again for a new code.",
        "denied": "GitHub authorization was declined. Start again if you want to connect this VM.",
        "rate_limited": "GitHub is limiting sign-in attempts. Wait a minute, then request a new code.",
        "tls_failed": "The VM could not establish HTTPS with GitHub. Check its clock and CA certificates.",
        "connection_failed": "The VM could not reach GitHub. Check its DNS and outbound HTTPS access.",
        "save_failed": "GitHub CLI could not save the login. Check the setup account’s credential directory permissions and free disk space.",
        "code_timeout": "The VM did not receive a GitHub device code. Check its outbound HTTPS access, then try again.",
        "device_unavailable": "GitHub CLI switched to a browser login on the VM. Try again or open Advanced GitHub credential settings to use a token.",
        "failed": "GitHub sign-in could not finish. Check the VM’s connection and try again.",
    }
    if snapshot is None:
        snapshot = state.git_settings.github_snapshot()
    if phase == "idle":
        saved = _github_account_label(snapshot)
        has_login = snapshot.get("github_user") or snapshot.get("github_present")
        messages[phase] = html.escape(saved) + (". Check access to verify it." if has_login else ".")
    message = f'<p role="status" tabindex="-1">{messages[phase]}</p>'
    if phase == "authorize":
        message += (f'<p>One-time code <strong><code data-github-device-code>{html.escape(detail)}</code></strong></p>'
                    '<div class="account-actions"><button class="account-secondary" type="button" data-github-copy-code hidden>Copy code</button>'
                    '<a href="https://github.com/login/device" target="_blank" rel="noopener noreferrer">Open GitHub to authorize</a>'
                    '<span data-github-copy-status role="status"></span></div>')

    def button(action: str, label: str, *, primary: bool = False) -> str:
        style = "" if primary else ' class="account-secondary"'
        return f'<form method="post" action="{action}">{csrf}<button type="submit"{style}>{label}</button></form>'

    actions = ""
    if phase in {"waiting", "authorize"}:
        actions = button(GITHUB_CANCEL_ACTION, "Cancel sign-in")
    elif not active:
        saved = bool(snapshot.get("github_user") or snapshot.get("github_present") or phase in {"complete", "rejected"})
        prefer_check = saved and phase in {"idle", "complete", "unavailable"}
        login = button(GITHUB_LOGIN_ACTION, "Reconnect GitHub" if saved else "Sign in to GitHub", primary=not prefer_check)
        check = button(GITHUB_CHECK_ACTION, "Check GitHub access", primary=prefer_check)
        actions = check + login if prefer_check else login
        if not prefer_check and (saved or snapshot.get("github_error") or phase == "unavailable"):
            actions += check
    return (f'<div data-github-login-state="{"running" if active else "ready"}">{message}'
            f'<div class="account-actions">{actions}</div></div>')


def render_credentials(state, page_style: str, query: dict[str, str], *, error: str = "",
                       error_heading: str = "Settings could not be saved", github_sign_in: bool = False,
                       identity_draft: tuple[str, str] | None = None, failed_token_action: str = "") -> str:
    features = state.features()
    agent_tools = features.tools & {"codex", "claude", "opencode"}
    snapshot = state.git_settings.snapshot()
    escape = html.escape
    csrf = f'<input type="hidden" name="csrf" value="{escape(state.csrf_token, quote=True)}">'
    username = escape(state.manifest["username"])
    host = escape(state.manifest["host"])
    status = ""
    if error:
        status = f'<aside class="status failed" role="alert" tabindex="-1" autofocus><strong>{escape(error_heading)}</strong><p>{escape(error)}</p></aside>'
    elif query.get("saved") in _MESSAGES:
        status = f'<aside class="status complete" role="status"><p>{_MESSAGES[query["saved"]]}</p></aside>'
    header = f'''<header><p class="eyebrow">Basaltwater web panel</p><h1>Git &amp; credentials</h1>
<p class="lede">Account settings for <strong>{username}</strong> on <code>{host}</code>.</p></header>'''
    content = status
    if not snapshot["available"]:
        content += '<p class="empty">Account editing requires a panel running as the non-root setup user with an owned home. Root-profile panels use a dedicated service account; configure Git and credentials through the controller for the intended user.</p>'
    else:
        author, address = identity_draft or (str(snapshot["name"]), str(snapshot["email"]))
        name = escape(_redact_log_message(author), quote=True)
        email = escape(_redact_log_message(address), quote=True)
        identity_error = ""
        if identity_draft is not None:
            identity_error = status
            content = ""
        git_error = f'<p role="status">{escape(str(snapshot["git_error"]))}</p>' if snapshot["git_error"] else ""
        github_error = f'<p role="status">{escape(str(snapshot["github_error"]))}</p>' if snapshot["github_error"] else ""
        disabled = ' disabled aria-describedby="github-transport-help"' if not state.credential_transport_available() else ""
        transport_help = (
            '<p id="github-transport-help">Token changes require this panel over HTTPS. Add <code>--ssl</code> through setup, or configure the account’s GitHub CLI over SSH.</p>'
            if disabled else '<p id="github-transport-help">Tokens are written privately on this VM and are never displayed after submission.</p>'
        )
        identity_open = ' open' if "gh" not in features.tools or query.get("saved") == "identity" or identity_draft is not None else ""
        identity = f'''
<section class="account-section" id="git-identity">
<details{identity_open}><summary>Git commit identity</summary>
<p>Used when creating commits on this VM.</p>{git_error}{identity_error}
<form class="account-form" method="post" action="/actions/credentials/identity">{csrf}
<label>Author name<input name="name" value="{name}" maxlength="256" autocomplete="name" required></label>
<label>Author email<input name="email" type="email" value="{email}" maxlength="320" autocomplete="email" required></label>
<div class="account-wide account-actions"><button type="submit">Save commit identity</button></div></form>
<details><summary>Controller defaults and per-VM overrides</summary>
<p>Setup fills missing name and email from the controller even without a GitHub credential transfer. Existing VM values are retained.</p>
<pre><code>basaltw patch HOST USER --git-name 'Author Name' --git-email author@example.net</code></pre>
<p>Explicit controller overrides are saved per VM and reapplied on setup reruns. Update an explicit controller override to retain a panel edit.</p></details></details></section>'''
        if "gh" in features.tools:
            readiness = '<a href="/agents?view=diagnostics">Agent readiness</a> provides additional diagnostics.' if features.agents else ""
            login_controls = '<p>Open this panel over authenticated HTTPS to sign in from your browser.</p>'
            if github_sign_in:
                login_controls = (f'<div data-github-login="{GITHUB_LOGIN_STATUS}">{render_github_login(state, snapshot)}'
                                  '<p data-github-login-error role="status"></p>'
                                  '<noscript><p><a href="/credentials#github-token">Refresh sign-in status</a></p></noscript></div>')
            content += f'''<section class="account-section" id="github-token" aria-labelledby="github-token-heading">
{render_heading("GitHub access", "access", heading_id="github-token-heading")}
<p>Connect this VM to browse your GitHub repositories and prepare private releases.</p>{github_error}
{login_controls}
<details{" open" if failed_token_action else ""}><summary>Advanced GitHub credential settings</summary>
<p>Use a fine-grained token limited to the repositories this VM needs. Contents read permits cloning; Contents write permits pushing. Other GitHub operations may need more permissions.</p>
<form class="account-form" method="post" action="/actions/credentials/github" autocomplete="off">{csrf}
<label class="account-wide">New GitHub access token<input name="token" type="password" maxlength="8192" autocomplete="new-password" spellcheck="false" required{disabled}></label>
<div class="account-wide account-actions"><button type="submit"{disabled}>Save or replace token</button><p>Replaces the stored github.com entry for this account and configures Git to use GitHub CLI. Other hosts are retained.</p></div></form>
{transport_help}
<details{" open" if failed_token_action == "github-remove" else ""}><summary>Remove stored GitHub access</summary><p>This removes the github.com entry from this VM's credential file. Credentials in a keyring or environment remain separate. It does not revoke the token at GitHub.</p>
<form method="post" action="/actions/credentials/github-remove">{csrf}
<label><input name="confirmation" type="checkbox" value="remove" required> Remove the stored github.com entry</label>
<div class="account-actions"><button class="account-secondary" type="submit"{disabled}>Remove stored entry</button></div></form></details>
<p>Inspect authenticated access from the VM with <code>gh auth status --hostname github.com</code>, then test the intended repository. {readiness}</p></details></section>'''
        content += identity
    login = shlex.join(["basaltw", "agent", "auth", "login", state.manifest["host"], state.manifest["username"]])
    if agent_tools:
        codex_login = f'<p>Codex subscription sessions belong to each VM. From the controller, start a device login and authorize its code in your browser:</p><pre><code>{escape(login)}</code></pre>' if "codex" in agent_tools else ""
        other_login = '<p>Claude Code and OpenCode use their own sign-in flows or explicit credential file imports through <code>basaltw agent auth set</code>.</p>' if agent_tools & {"claude", "opencode"} else ""
        content += f'''<section class="account-section" id="provider-sign-in" aria-labelledby="provider-sign-in-heading">
{render_heading("Agent sign-in", "agent-tools", heading_id="provider-sign-in-heading")}
{codex_login}{other_login}
<a class="refresh-link" href="/agents?view=diagnostics">View tool credentials and readiness</a></section>'''
    footer = '<footer><a href="/">Back to dashboard</a><span>Settings apply to this VM account</span></footer>'
    return render_document(title="Git & credentials", style=page_style + _STYLE, header=header, content=content,
                           navigation=state.navigation("credentials"), footer=footer)

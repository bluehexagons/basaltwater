"""Account-scoped Git and credential settings for the authenticated panel."""

from __future__ import annotations

import html
import shlex
import urllib.parse

from common.service_tools.web_panel_diagnostics import _redact_log_message
from common.service_tools.web_panel_templates import render_document, render_heading
from lib.agent_github import ACTIVE_LOGIN
from lib.validation import validate_git_author_email, validate_git_author_name


GITHUB_LOGIN_ACTION = "/actions/credentials/github-login"
GITHUB_CANCEL_ACTION = "/actions/credentials/github-cancel"
GITHUB_CHECK_ACTION = "/actions/credentials/github-check"
GITHUB_LOGIN_STATUS = "/credentials/github-status"
GITHUB_REPOSITORIES = "/publishing/github-repositories"
GITHUB_SIGN_IN_LINK = ('<a href="/credentials#github-token" target="_blank" rel="noopener noreferrer">'
                       'Open GitHub sign-in (new tab)</a>')

_STYLE = """
.account-section { padding:16px 18px; border:1px solid var(--divider); border-left:3px solid var(--sea);
  border-radius:10px; background:var(--panel); }
.account-section h2 { margin-bottom:8px; }
.account-section > details:first-child { margin-top:0; }
.account-section > details:first-child > summary { font-size:1.05rem; font-weight:700; }
.account-section .status { margin:8px 0; }
.account-section .status:focus { outline:3px solid var(--accent); outline-offset:2px; }
.account-section p { margin:8px 0; color:var(--muted); font-size:.9375rem; }
.account-section :is([role=status],.status p) { color:var(--text); }
.account-section summary { font-weight:650; }
.account-section summary .badge { margin-inline-start:8px; vertical-align:middle; }
.account-section details + details, .account-section > details:not(:first-child) { border-top:1px solid var(--divider); }
.account-section .account-token { min-width:0; border:0; margin:0; padding:0; }
.account-section .account-token:disabled { opacity:.75; }
.account-section .account-token:enabled + .account-wait { display:none; }
.account-section .account-confirm { display:flex; gap:10px; align-items:center; min-height:44px; cursor:pointer; }
.account-confirm input { width:18px; height:18px; flex:none; margin:0; accent-color:var(--accent); }
.account-section .account-remove { background:var(--panel); color:var(--bad); border:1px solid var(--bad); }
.account-section .account-actions a { display:inline-flex; align-items:center; min-height:44px; }
.account-section .account-device { padding:14px; margin:12px 0; background:var(--bg); border-radius:8px; }
.account-device [data-github-device-code] { display:block; margin-top:4px; color:var(--text); font-size:1.55rem; letter-spacing:.09em; user-select:all; }
.account-device .account-actions { margin:4px 0 0; }
.account-device .account-authorize { padding:8px 14px; background:var(--accent); color:var(--panel); border-radius:8px; font-weight:700; text-decoration:none; }
.account-device .account-authorize:hover { text-decoration:underline; }
.account-section [data-github-login-error]:empty { margin:0; }
.account-section [data-github-login-error]:not(:empty) { color:var(--bad); }
.account-section .account-actions form, .account-section .account-actions p { margin:0; }
.account-section .account-actions:empty { display:none; }
.account-section .account-form .account-actions { margin-top:0; }
.account-form { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:12px; margin-top:14px; }
.account-form label { font-size:.85rem; font-weight:650; }
.account-form input { display:block; width:100%; min-height:44px; padding:8px 10px; margin-top:5px;
  border:1px solid var(--line); border-radius:7px; background:var(--bg); color:var(--text); font:inherit; font-weight:400; font-size:1rem; }
.account-form input[aria-invalid] { border-color:var(--bad); }
.account-form .account-wide { grid-column:1/-1; }
.account-actions { display:flex; flex-wrap:wrap; align-items:center; gap:12px; margin-top:12px; }
.account-actions p { flex:1; min-width:min(100%,240px); }
.account-section + .account-section { margin-top:16px; }
.account-secondary { background:var(--sea-soft); color:var(--sea); }
.account-section button { min-height:44px; }
.account-note { margin:14px 0; }
@media(max-width:650px) { .account-form { grid-template-columns:minmax(0,1fr); }
  .account-section summary .badge { display:block; width:fit-content; margin:6px 0 0; }
  .account-actions > form { width:100%; }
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


def render_github_login(state, snapshot: dict | None = None, *, login: tuple[str, str] | None = None) -> str:
    phase, detail = login or state.git_settings.github_login.snapshot()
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
        message += (f'<div class="account-device"><p>One-time code <strong><code data-github-device-code>{html.escape(detail)}</code></strong></p>'
                    '<div class="account-actions"><button class="account-secondary" type="button" data-github-copy-code hidden>Copy code</button>'
                    '<a class="account-authorize" href="https://github.com/login/device" target="_blank" rel="noopener noreferrer">Open GitHub to authorize</a>'
                    '<span data-github-copy-status role="status"></span></div></div>')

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
    if phase == "complete" and "publishing" in state.features().pages:
        actions += '<a href="/publishing/github-project">Import from GitHub</a>'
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
    invalid = {}
    if identity_draft is not None:
        for key, check, value, hint in (
            ("name", validate_git_author_name, identity_draft[0], "Enter a name without angle brackets or leading or trailing spaces."),
            ("email", validate_git_author_email, identity_draft[1], "Enter a valid author email without spaces."),
        ):
            try:
                check(value)
            except ValueError:
                invalid[key] = hint
        if invalid:
            error = " ".join(invalid.values())
    if error:
        status = f'<aside class="status failed" role="alert" tabindex="-1" autofocus><strong>{escape(error_heading)}</strong><p>{escape(error)}</p></aside>'
    elif query.get("saved") in _MESSAGES:
        status = f'<aside class="status complete" role="status"><p>{_MESSAGES[query["saved"]]}</p></aside>'
    header = f'''<header><p class="eyebrow">Workspace</p><h1>Git &amp; credentials</h1>
<p class="lede">Account settings for <strong>{username}</strong> on <code>{host}</code>.</p></header>'''
    content = status
    if not snapshot["available"]:
        content += '<p class="empty">Account editing requires a panel running as the non-root setup user with an owned home. Root-profile panels use a dedicated service account; configure Git and credentials through the controller for the intended user.</p>'
    else:
        author, address = identity_draft or (str(snapshot["name"]), str(snapshot["email"]))
        name = escape(_redact_log_message(author), quote=True)
        email = escape(_redact_log_message(address), quote=True)
        identity_status = ""
        if identity_draft is not None or query.get("saved") == "identity":
            identity_status, content = status, ""
        name_invalid = ' aria-invalid="true"' if "name" in invalid else ""
        email_invalid = ' aria-invalid="true"' if "email" in invalid else ""
        git_error = f'<p role="status">{escape(str(snapshot["git_error"]))}</p>' if snapshot["git_error"] else ""
        github_error = f'<p role="status">{escape(str(snapshot["github_error"]))}</p>' if snapshot["github_error"] else ""
        disabled = ' disabled aria-describedby="github-transport-help"' if not state.credential_transport_available() else ""
        transport_help = (
            '<p id="github-transport-help">Token changes require this panel over HTTPS. Add <code>--ssl</code> through setup, or configure the account’s GitHub CLI over SSH.</p>'
            if disabled else '<p id="github-transport-help">Tokens are written privately on this VM and are never displayed after submission.</p>'
        )
        identity_open = ' open' if "gh" not in features.tools or identity_status or git_error else ""
        identity_state = ("Check settings" if git_error else "Configured" if snapshot["name"] and snapshot["email"]
                          else "Incomplete" if snapshot["name"] or snapshot["email"] else "Not set")
        identity_tone = "warning" if git_error else "success" if identity_state == "Configured" else ""
        identity = f'''
<section class="account-section" id="git-identity">
<details{identity_open}><summary>Git commit identity <span class="badge {identity_tone}">{identity_state}</span></summary>
<p>New commits use this name and email unless a repository overrides them. Publishing does not require a commit identity.</p>{git_error}{identity_status}
<form class="account-form" method="post" action="/actions/credentials/identity">{csrf}
<label>Author name<input name="name" value="{name}" maxlength="256" autocomplete="name" required{name_invalid}></label>
<label>Author email<input name="email" type="email" value="{email}" maxlength="320" autocomplete="email" required{email_invalid}></label>
<div class="account-wide account-actions"><button type="submit">Save commit identity</button></div></form>
<details><summary>Controller defaults and per-VM overrides</summary>
<p>Setup fills missing name and email from the controller even without a GitHub credential transfer. Existing VM values are retained.</p>
<pre><code>basaltw patch HOST USER --git-name 'Author Name' --git-email author@example.net</code></pre>
<p>Explicit controller overrides are saved per VM and reapplied on setup reruns. Update an explicit controller override to retain a panel edit.</p></details></details></section>'''
        if "gh" in features.tools:
            readiness = '<a href="/agents?view=diagnostics">Agent readiness</a> provides additional diagnostics.' if features.agents else ""
            login_controls = '<p>Open this panel over authenticated HTTPS to sign in from your browser.</p>'
            busy = ""
            if github_sign_in:
                login_state = state.git_settings.github_login.snapshot()
                busy = " disabled" if login_state[0] in ACTIVE_LOGIN else ""
                login_controls = (f'<div data-github-login="{GITHUB_LOGIN_STATUS}">{render_github_login(state, snapshot, login=login_state)}'
                                  '<p data-github-login-error role="status"></p>'
                                  '<noscript><p><a href="/credentials#github-token">Refresh sign-in status</a></p></noscript></div>')
            token_error = ""
            if failed_token_action:
                token_error, content = status, ""
            content += f'''<section class="account-section" id="github-token" aria-labelledby="github-token-heading">
{render_heading("GitHub access", "access", heading_id="github-token-heading")}
<p>Connect this VM to browse your GitHub repositories and prepare private releases.</p>{github_error}
{login_controls}
<details{" open" if failed_token_action else ""}><summary>Advanced GitHub credential settings</summary>
<fieldset class="account-token" aria-label="Stored GitHub access"{busy}>
<p>Use a fine-grained token limited to the repositories this VM needs. Contents read permits cloning; Contents write permits pushing. Other GitHub operations may need more permissions.</p>
{token_error if failed_token_action == "github" else ""}
<form class="account-form" method="post" action="/actions/credentials/github" autocomplete="off">{csrf}
<label class="account-wide">New GitHub access token<input name="token" type="password" maxlength="8192" autocomplete="new-password" spellcheck="false" required{disabled}></label>
<div class="account-wide account-actions"><button type="submit"{disabled}>Save or replace token</button><p>Replaces the stored github.com entry for this account and configures Git to use GitHub CLI. Other hosts are retained.</p></div></form>
{transport_help}
<details{" open" if failed_token_action == "github-remove" else ""}><summary>Remove stored GitHub access</summary><p>This removes the github.com entry from this VM's credential file. Credentials in a keyring or environment remain separate. It does not revoke the token at GitHub.</p>
<form method="post" action="/actions/credentials/github-remove">{csrf}
{token_error if failed_token_action == "github-remove" else ""}
<label class="account-confirm"><input name="confirmation" type="checkbox" value="remove" required{disabled}> Remove the stored github.com entry</label>
<div class="account-actions"><button class="account-remove" type="submit"{disabled}>Remove stored entry</button></div></form></details>
</fieldset><p class="account-wait">Finish or cancel GitHub sign-in before changing stored access.</p>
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

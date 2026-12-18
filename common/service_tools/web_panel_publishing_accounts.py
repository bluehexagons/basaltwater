"""Publishing sign-in sessions, saved accounts and account status updates."""

from __future__ import annotations

from common.service_tools.web_panel_publishing_components import (
    _PROVIDERS, _disclose, _escape, _hidden, _input, _panel, _publishing_form, _status, _time,
)
from lib.publishing_steam import api_key_saved


ACCOUNT_STATUS_PATH = "/publishing/account-status"


def render_publishing_account_status(state) -> str:
    """Read native login progress before the saved account it may have updated."""
    features = state.features()
    sessions = state.publishing_auth.views()
    return _account_cards(state.publishing.account_status(), sessions, _publishing_form(state, True),
                          features.tools, secure=True, steam_key="steamcmd" in features.tools and api_key_saved(state.publishing))


def _account_cards(snapshot, sessions, form, tools, *, secure: bool, steam_key: bool, account_action: str = "") -> str:
    sessions = [session for session in sessions if session["provider"] in tools]
    content = f'<div data-publishing-accounts="{ACCOUNT_STATUS_PATH}"><div data-publishing-list="sessions">'
    for session in sessions:
        service_label = _PROVIDERS[session["provider"]]
        waiting = session["state"] == "running"
        label, tone = ("In progress", "active") if waiting else ("Finished", "success") if session["state"] == "complete" else ("Sign-in failed", "error")
        content += (f'<article class="publishing-card publishing-session" tabindex="-1" data-publishing-card="{_escape(session["id"])}"'
                    f' data-state="{_escape(session["state"])}"><div class="publishing-heading"><h2 data-sign-in-title>{service_label} sign-in</h2>')
        content += _status(label, tone) + '</div><p data-sign-in-message>' + _escape(session["message"]) + '</p>'
        if session.get("link"):
            content += ('<p><a href="' + _escape(session["link"]) + '" target="_blank" rel="noopener noreferrer">Open itch.io sign-in in a new tab</a></p>'
                        '<p>After approving, the new tab may show a connection error at <code>127.0.0.1</code>. '
                        'Copy the full address from that tab’s address bar and paste it below.</p>')
        if waiting:
            challenge = {"password": "Steam password", "guard": "Steam Guard code", "redirect": "Butler callback URL"}.get(session["challenge"])
            if challenge:
                content += form("login-input", _hidden("id", session["id"]) + _hidden("challenge", session["challenge"]) +
                                _input("response", challenge, kind="password"),
                                "Finish itch.io sign-in" if session["challenge"] == "redirect" else "Continue sign-in",
                                fragment="accounts", style="primary")
            content += form("login-cancel", _hidden("id", session["id"]), "Cancel sign-in", fragment="accounts")
        content += '</article>'
    content += '</div><div class="publishing-grid" data-publishing-list="providers">'
    accounts = {item["id"]: item for item in snapshot["accounts"]}
    available_accounts = False
    for tool in snapshot["tools"]:
        if not tool["installed"] or tool["provider"] not in tools:
            continue
        service = tool["provider"]
        available_accounts = True
        account = accounts.get(service, {})
        name = _PROVIDERS[service]
        local_session = tool["local_session"]
        if local_session == "unsafe-permissions":
            status, tone = "Fix session file permissions", "error"
        elif account.get("state") == "needs-login" or local_session == "absent":
            status, tone = "Sign-in needed", "attention"
        else:
            status, tone = "Local session saved", "neutral"
        content += (f'<article class="publishing-card" id="account-{service}" data-publishing-card="{service}">'
                    f'<div class="publishing-heading"><h2>{name}</h2>' + _status(status, tone) + '</div>')
        if local_session == "present-unverified":
            content += '<p class="publishing-muted">The provider checks the saved session when you upload.</p>'
        if account.get("observed_at"):
            content += '<p class="publishing-muted">Last sign-in attempt ' + _time(account["observed_at"]) + '</p>'
        fields = _hidden("provider", service)
        if service == "steamcmd":
            fields += _input("username", "Steam account name", account.get("username", ""))
        signing_in = any(session["provider"] == service and session["state"] == "running" for session in sessions)
        if secure and not signing_in:
            if service == "butler":
                key_form = ('<p><a href="https://itch.io/user/settings/api-keys" target="_blank" rel="noopener noreferrer">Open itch.io API keys in a new tab</a>. '
                            'Generate a key for this VM and paste it below. It carries your account’s API permissions.</p>' +
                            form("itch-key", _input("api_key", "itch.io API key", kind="password"),
                                 "Verify and save key", fragment="accounts", style="primary"))
                content += _disclose("Replace with an itch.io API key", key_form, opened=account_action == "itch-key") if status == "Local session saved" else key_form
                if local_session == "absent":
                    authorize = '<p>Grant Butler access on itch.io and paste the callback address here.</p>'
                    authorize += form("login", fields, "Start Butler authorization", fragment="accounts")
                else:
                    authorize = '<p>Remove the saved session to start a fresh browser authorization.</p>'
                content += _disclose("Authorize Butler in the browser", authorize, opened=account_action == "login-butler")
            else:
                content += form("login", fields, "Sign in to " + name, fragment="accounts", style="primary")
            if local_session != "absent" or service == "steamcmd" and steam_key:
                credentials = "Steam sign-in and any saved Steamworks API key" if service == "steamcmd" else "itch.io sign-in or API key"
                warning = (f"<p>This removes the {credentials} from this VM. It also pauses {name} schedules for local "
                           "and shared builds and cancels their queued work. GitHub release schedules continue.</p>")
                content += _disclose("Remove saved session", warning + form("logout", _hidden("provider", service) +
                                     _input("confirmation", "Type remove to confirm"), "Remove local session",
                                     fragment="accounts", style="danger"), opened=account_action == "logout-" + service)
        link = "https://itch.io/docs/butler/login.html" if service == "butler" else "https://partner.steamgames.com/doc/sdk/uploading"
        content += '<p><a href="' + link + '">' + ("Butler sign-in guide" if service == "butler" else "SteamPipe upload guide") + '</a></p></article>'
    if not available_accounts:
        content += '<p class="empty" data-publishing-card="empty">Install Butler or SteamCMD on this VM to manage publishing accounts here.</p>'
    content += '</div>'
    return content + '</div>'


def render_accounts(snapshot, sessions, form, tools, *, secure: bool, account_action: str, steam_key: bool, notice: str) -> str:
    content = '<section id="accounts" class="publishing-section">' + notice
    if any(session["state"] == "running" and session["provider"] in tools for session in sessions):
        content += ('<p class="publishing-error" data-publishing-update-error role="status"></p>'
                    '<span class="panel-announcement" data-publishing-announcement role="status"></span>'
                    '<noscript><form class="publishing-form" method="get" action="/publishing">'
                    '<input type="hidden" name="view" value="accounts"><button class="publishing-button secondary">Refresh sign-in status</button></form></noscript>')
    content += _account_cards(snapshot, sessions, form, tools, secure=secure, steam_key=steam_key, account_action=account_action)
    if "steamcmd" in tools and secure:
        content += _disclose("Steamworks API · " + ("Key saved" if steam_key else "Setup available"),
                             '<div id="steamworks-api"><p>With a publisher API key, the panel sets each release live on its testing, version and previous-release branches after the upload. You still switch Default in Steamworks. SteamCMD sign-in handles uploads.</p>'
                             '<p><a href="https://partner.steamgames.com/doc/webapi_overview/auth">Steamworks publisher key setup</a>. The key’s group needs access to the app.</p>' +
                             form("steam-api", _input("key", "Steam publisher API key", kind="password"), "Save API key", fragment="accounts") + '</div>',
                             opened=account_action == "steam-api")
    content += '</section>'
    if "gh" in tools:
        content += _panel("GitHub", '<p>Publishing uses the VM’s GitHub login for repository and release access.</p>'
                                  '<p><a href="/credentials#github-token">Manage GitHub sign-in</a></p>')
    return content

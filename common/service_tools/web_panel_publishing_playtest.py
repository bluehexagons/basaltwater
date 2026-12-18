"""Launch the reviewed builds without mixing Testing and Default links."""

from __future__ import annotations

from common.service_tools.web_panel_publishing_components import _escape
from lib.publishing_rollouts import EDITIONS


def itch_page(target: str) -> str:
    owner, slug = target.partition(":")[0].split("/", 1)
    return f"https://{owner}.itch.io/{slug}"


def storefronts(current: list[dict], stage: str) -> str:
    pages = {}
    steam = []
    for details in current:
        track = details["rollout"]["track"]
        edition = EDITIONS[track.get("edition", "full")]
        for item in details["members"]:
            member = item["member"]
            target = member["target"]
            if member["provider"] == "butler":
                game, _, channel = target.partition(":")
                pages.setdefault(game, {}).setdefault(edition, []).append(channel)
            else:
                branch = _escape(track["branch"])
                hint = (f'Select <strong>{branch}</strong> under Properties → Betas before launching.'
                        if stage == "testing" else 'Opt out of betas before launching.')
                build = (details["release"] or {}).get("build_id", "")
                steam.append(f'<li><a href="steam://run/{_escape(target)}">Open {edition.lower()} in Steam</a>'
                             f'<div>App {_escape(target)} {" · BuildID " + _escape(build) if build else ""}</div>'
                             f'<p class="publishing-muted">{hint}</p></li>')
    links = []
    for game, editions in pages.items():
        channels = "".join(f'<div>{edition} · {_escape(", ".join(names))}</div>' for edition, names in editions.items())
        url = _escape(itch_page(game))
        links.append(
            f'<li data-storefront><a href="{url}" target="_blank" rel="noopener noreferrer">'
            f'Open {_escape(game)} on itch.io ↗</a>{channels}'
            '<div class="publishing-links"><button type="button" class="publishing-button secondary" '
            'data-copy-page hidden>Copy page link</button><span class="publishing-muted" role="status"></span></div></li>')
    return '<ul class="release-launch">' + "".join(links + steam) + '</ul>'

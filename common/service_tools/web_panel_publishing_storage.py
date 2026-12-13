"""Preview publisher-owned storage before confirming removal."""

from __future__ import annotations

from common.service_tools.web_panel_publishing_components import _checkbox, _escape, _hidden, _link, _panel, _status, _time
from common.service_tools.web_panel_storage_usage import _size
from lib.publishing_storage_plan import estimate, inventory, plan, StoragePlanError


def _summary(savings):
    locations = savings["locations"]
    content = '<p><strong>' + _size(sum(locations.values())) + ' estimated recovery</strong></p>'
    content += "".join('<p>' + _escape(mount) + ' · ' + _size(size) + '</p>' for mount, size in sorted(locations.items()))
    if savings["shared"]:
        content += f'<p>Shared files kept for other builds · {savings["shared"]}</p>'
    if savings["unknown"]:
        content += f'<p>Files with unknown size excluded · {savings["unknown"]}</p>'
    return content


def _row(item, *, choose=False):
    key = item["id"]
    files = item["files"].values()
    size = _size(sum(amount or 0 for _, amount in files))
    if any(amount is None for _, amount in files):
        size = "Size unknown"
    location = ", ".join(sorted({mount for mount, _ in files})) or "External source kept"
    name = _escape(item["version"] + " · " + item["target"])
    info = _escape(item["project"] + " · " + location) + ' · ' + _time(item["created"])
    label = '<strong>' + name + '</strong><small>' + info + '</small>'
    if choose:
        label = ('<label class="publishing-checkbox"><input type="checkbox" name="artifact" value="' +
                 _escape(key) + '"><span>' + label + '</span></label>')
    else:
        label = '<div>' + label + '</div>'
    holds = "".join(_status(reason) for reason in item["holds"])
    return ('<li class="runner-row">' + label + '<div class="publishing-links">' + holds +
            '<strong>' + size + '</strong>' + _link("View build", "builds", build=key) + '</div></li>')


def render_storage(manager, form, selection):
    warning = ""
    with manager.store.transaction() as db:
        if selection:
            try:
                chosen, savings, token = plan(db, selection)
            except StoragePlanError as exc:
                warning = '<p role="alert" class="status">' + _escape(exc) + '</p>'
            else:
                fields = _hidden("selected", " ".join(selection)) + _hidden("revision", token)
                fields += _checkbox("confirmation", "Remove these prepared builds and their unshared files permanently.", required=True)
                return _panel("Review cleanup", _summary(savings) +
                              '<ul class="runner-list">' + "".join(_row(item) for item in chosen) + '</ul>' +
                              '<p>Original exports, external ZIPs and upload receipts stay in place. '
                              'Files are removed in the background after confirmation.</p>' +
                              form("storage-remove", fields, "Remove selected builds", style="danger") +
                              _link("Back to storage planner", "storage"))
        builds = inventory(db)
        pending = db.execute("SELECT count(*) FROM records WHERE kind='archive_cleanup'").fetchone()[0]
    available = [b for b in builds if not b["holds"]]
    protected = [b for b in builds if b["holds"]]
    summary = _summary(estimate(builds, {item["id"] for item in available}))
    summary += ('<p>Estimate for all eligible builds using recorded file sizes. Shared archives count once. '
                'Disk usage can differ if files changed or storage is offline.</p>')
    if pending:
        summary += '<p role="status">Pending file cleanups · ' + str(pending) + '. Unavailable storage is retried automatically.</p>'
    content = warning + _panel(f"{len(available)} eligible · {len(protected)} protected", summary)
    if available:
        choices = ('<ul class="runner-list publishing-wide">' +
                   "".join(_row(item, choose=True) for item in available) + '</ul>')
        content += _panel("Choose up to 15 builds", form("artifact-remove", choices, "Preview cleanup", style="primary"))
    if protected:
        content += _panel("Protected builds", '<ul class="runner-list">' + "".join(_row(item) for item in protected) + '</ul>')
    return content

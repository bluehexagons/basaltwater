"""Detect newer storefront assignments when reviewing a project release."""

from __future__ import annotations

from typing import NamedTuple


class RecordedBuild(NamedTuple):
    run: str
    receipt: str | None
    version: str | None


def itch_uploads(db):
    """Latest successful receipt per channel, including standalone uploads."""
    channels = {}
    for target, run, receipt, version in db.execute("""
        SELECT json_extract(document, '$.project_config.target'), id, json_extract(document, '$.receipt'),
               json_extract(document, '$.build_id')
        FROM records WHERE kind='runs' AND json_extract(document, '$.operation')='upload'
        AND json_extract(document, '$.project_config.provider')='butler'
        AND json_extract(document, '$.state') IN ('uploaded','operator-confirmed')
        AND json_extract(document, '$.itch_observation.result') IS NOT 'failed'
        ORDER BY coalesce(json_extract(document, '$.finished'), json_extract(document, '$.created')) DESC, rowid DESC
    """):
        channels.setdefault(target, RecordedBuild(run, receipt, version))
    return channels


class PlaytestBuilds:
    """Compare a release with the latest local receipts for its destinations."""

    def __init__(self, db):
        self.channels = itch_uploads(db)
        self.branches = {}
        for app, branch, build, run, version in db.execute("""
            SELECT json_extract(upload.document, '$.project_config.target'),
                   json_extract(release.document, '$.branch'), json_extract(release.document, '$.build_id'),
                   upload.id, json_extract(upload.document, '$.build_id')
            FROM records AS release JOIN records AS upload ON upload.kind='runs'
                AND upload.id=json_extract(release.document, '$.run')
            WHERE release.kind='releases' AND json_extract(release.document, '$.state') IN ('operator-confirmed','verified')
            ORDER BY coalesce(json_extract(release.document, '$.confirmed_at'),
                              json_extract(release.document, '$.finished')) DESC, release.rowid DESC
        """):
            self.branches.setdefault((app, branch.casefold()), RecordedBuild(run, build, version))

    def changed(self, member, run, switch) -> bool:
        target = member["target"]
        if member["provider"] == "steamcmd":
            if not switch:
                return False
            build = self.branches.get((target, switch["branch"].casefold()))
            return bool(build and build.receipt != switch["build_id"])
        latest = self.channels.get(target)
        if not latest or latest.run == run["id"]:
            return False
        # An operator's free-form reconciliation note is not a Butler BuildID.
        receipt = str(run.get("receipt", ""))
        return not (receipt.isdecimal() and receipt == latest.receipt)

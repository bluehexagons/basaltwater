"""Read build source observations off the web request path."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from threading import Lock, Thread
import time

from lib.publishing_archive import _load_archive_record
from lib.publishing_artifacts import load_completion
from lib.publishing_build_reports import read_report
from lib.publishing_github import GitHubRetry, recent_workflow_runs
from lib.setup_directories import directory_fd


@dataclass(frozen=True)
class BuildSource:
    kind: str
    location: str
    record: str = ""
    private: bool = False


def project_build_sources(project: dict) -> list[BuildSource]:
    sources = []
    if project.get("github_repository"):
        sources.append(BuildSource("github", project["github_repository"].lower(),
                                   private=bool(project.get("github_private"))))
    if project.get("archive_root"):
        sources.append(BuildSource("archive", project["archive_root"]))
    elif root := project.get("build_root") or project.get("repository"):
        sources.append(BuildSource("local", root, record=project["record"]))
    return sources


def _completed_build(source: BuildSource) -> dict:
    if source.kind == "local":
        target = Path(source.location) / source.record
        report = None
        version = ""
        try:
            with directory_fd(str(target.parent)) as fd:
                try:
                    report = read_report(fd, target.name + ".build-status.json")
                except ValueError:
                    pass
        except FileNotFoundError:
            pass
        try:
            record, _ = load_completion(source.location, source.record)
            version = record["build_id"]
        except FileNotFoundError:
            pass
        return {"version": version, "job": report}
    try:
        with directory_fd(source.location) as fd:
            record = _load_archive_record(fd, optional=True)
            try:
                report = read_report(fd)
            except ValueError:
                report = None
    except FileNotFoundError:
        return {}
    return {"version": record["build_id"] if record else "", "job": report}


class PublishingBuildStatus:
    """Share bounded observations across browsers and destinations using the same source."""

    def __init__(self, home: Path):
        self.home = home
        self._lock = Lock()
        self._cache: dict[BuildSource, dict] = {}
        self._running: set[str] = set()
        self._github_next = {False: 0.0, True: 0.0}

    def readings(self) -> dict[BuildSource, dict]:
        with self._lock:
            return dict(self._cache)

    def request(self, sources: Iterable[BuildSource]) -> None:
        sources = tuple(dict.fromkeys(sources))
        current = time.monotonic()
        with self._lock:
            self._cache = {source: self._cache[source] for source in sources if source in self._cache}
            for kind in ("completed", "github"):
                if kind in self._running:
                    continue
                due = [source for source in sources
                       if (source.kind == "github") == (kind == "github")
                       and self._cache.get(source, {}).get("next", 0) <= current
                       and (kind == "completed" or self._github_next[source.private] <= current)]
                if not due:
                    continue
                # Process local records together. Stagger provider requests across repositories.
                if kind == "github":
                    due = [min(due, key=lambda source: self._cache.get(source, {}).get("checked", 0))]
                self._running.add(kind)
                try:
                    Thread(target=self._collect, args=(kind, due), name=f"publishing-status-{kind}", daemon=True).start()
                except RuntimeError:
                    self._running.remove(kind)
                    raise

    def _collect(self, kind: str, sources: list[BuildSource]) -> None:
        try:
            for source in sources:
                self._observe(source)
        finally:
            with self._lock:
                self._running.remove(kind)

    def _observe(self, source: BuildSource) -> None:
        github = source.kind == "github"
        error = ""
        delay = 180 if github else 10
        retry = 0.0
        try:
            data = ({"runs": recent_workflow_runs(self.home, source.location, private=source.private)}
                    if github else _completed_build(source))
        except GitHubRetry as exc:
            error = "GitHub Actions is temporarily unavailable."
            retry = max(0.0, exc.retry_at - time.time())
        except (OSError, RuntimeError, ValueError):
            error = ("Could not read GitHub Actions. Check repository access and Actions read permission."
                     if github else "Could not read the build source. Check the directory, mount and completion record.")
        with self._lock:
            current = time.monotonic()
            checked = time.time()
            previous = self._cache.get(source, {})
            if github:
                # An anonymous IP gets 60 requests per hour, also used by release preparation.
                self._github_next[source.private] = current + max(30 if source.private else 90, retry)
            self._cache[source] = {
                "data": previous.get("data", {}) if error else data,
                "observed": previous.get("observed") if error else checked,
                "checked": checked, "error": error, "next": current + max(delay, retry),
            }

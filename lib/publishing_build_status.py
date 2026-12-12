"""Read build source observations off the web request path."""

from __future__ import annotations

from collections.abc import Iterable
from contextlib import suppress
from dataclasses import dataclass
import os
from pathlib import Path
import stat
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
    workflow: str = ""


def project_build_sources(project: dict) -> list[BuildSource]:
    sources = []
    if project.get("github_repository"):
        sources.append(BuildSource("github", project["github_repository"].lower(),
                                   private=bool(project.get("github_private")), workflow=project.get("github_workflow", "")))
    if project.get("extra_depots") or project.get("github_attest"):
        return sources
    if project.get("archive_root"):
        sources.append(BuildSource("archive", project["archive_root"]))
    elif root := project.get("build_root") or project.get("repository"):
        sources.append(BuildSource("local", root, record=project["record"]))
    return sources


def _completed_build(source: BuildSource) -> dict:
    data: dict = {"version": "", "job": None}
    if source.kind == "local":
        target = Path(source.location) / source.record
        try:
            with directory_fd(str(target.parent)) as fd:
                _read_job(data, fd, target.name + ".build-status.json")
        except FileNotFoundError:
            pass
        try:
            record, _ = load_completion(source.location, source.record)
            data["version"] = record["build_id"]
        except FileNotFoundError:
            pass
        except ValueError:
            data["completion_error"] = "The completed export or its completion record is unavailable."
    else:
        with suppress(FileNotFoundError), directory_fd(source.location) as fd:
            _read_job(data, fd)
            try:
                if record := _load_archive_record(fd, optional=True):
                    archive = os.stat(record["archive"], dir_fd=fd, follow_symlinks=False)
                    if not stat.S_ISREG(archive.st_mode) or archive.st_nlink != 1 or archive.st_size != record["size"]:
                        raise FileNotFoundError
                    data["version"] = record["build_id"]
            except FileNotFoundError:
                data["completion_error"] = "The ZIP named by the completion record is missing or has changed."
            except ValueError:
                data["completion_error"] = "The shared ZIP completion record is invalid."
    return data


def _read_job(data: dict, fd: int, name: str | None = None) -> None:
    try:
        data["job"] = read_report(fd) if name is None else read_report(fd, name)
    except ValueError:
        data["job_error"] = "The builder’s status report is invalid."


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

    def request(self, sources: Iterable[BuildSource], *, partial: bool = False) -> None:
        """Refresh saved sources. Only a full listing can evict unrelated observations."""
        sources = tuple(dict.fromkeys(sources))
        current = time.monotonic()
        with self._lock:
            if not partial:
                self._cache = {source: self._cache[source] for source in sources if source in self._cache}
            elif len(self._cache) >= 400:
                self._cache = dict(sorted(self._cache.items(), key=lambda pair: pair[1]["checked"])[-200:])
            for kind in ("local", "archive", "github"):
                if kind in self._running:
                    continue
                due = [source for source in sources
                       if source.kind == kind
                       and self._cache.get(source, {}).get("next", 0) <= current
                       and (kind != "github" or self._github_next[source.private] <= current)]
                if not due:
                    continue
                # A slow SMB read must not hold up local exports or GitHub.
                # Stagger provider requests across repositories.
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
            data = ({"runs": recent_workflow_runs(self.home, source.location, private=source.private, workflow=source.workflow)}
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

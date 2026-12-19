"""Verify the published Guacamole package using Basaltwater's installer checks."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from desktop import guacamole_steps
from lib.github_api import open_github_request
from lib.guacamole_config import BUILD_REPOSITORY, GuacamoleBuild
from lib.release_management import RELEASE_PAGE_SIZE, setup_release_pages


def read_url(url: str, limit: int) -> bytes:
    request = Request(url, headers={"User-Agent": "Basaltwater-release-check"})
    with open_github_request(request, timeout=20, other_open=urlopen) as response:
        content = response.read(limit + 1)
    if len(content) > limit:
        raise ValueError("Response exceeds size limit")
    return content


def release_pages() -> list[list[dict]]:
    pages = []
    for page in range(1, 11):
        url = f"https://api.github.com/repos/{BUILD_REPOSITORY}/releases?per_page={RELEASE_PAGE_SIZE}&page={page}"
        rows = json.loads(read_url(url, 4 * 1024 * 1024))
        if not isinstance(rows, list) or len(rows) > RELEASE_PAGE_SIZE:
            raise ValueError("Invalid release inventory")
        if not all(
            isinstance(row, dict)
            and isinstance(row.get("tag_name"), str)
            and isinstance(row.get("draft"), bool)
            and isinstance(row.get("prerelease"), bool)
            for row in rows
        ):
            raise ValueError("Invalid release inventory")
        pages.append(rows)
        if len(rows) < RELEASE_PAGE_SIZE:
            return pages
    raise ValueError("Release inventory exceeds page limit")


def published_builds(pages: list[list[dict]]) -> list[GuacamoleBuild]:
    builds = set()
    for page in pages:
        for release in page:
            tag = release["tag_name"]
            if release["draft"] or release["prerelease"] or not tag.startswith("v"):
                continue
            try:
                builds.add(GuacamoleBuild(tag[1:]))
            except ValueError:
                continue
    return sorted(builds, key=lambda build: build.order)


def verify_release() -> dict:
    result = {"ok": False, "download_verified": False, "stage": "inventory"}
    try:
        pages = release_pages()
        builds = published_builds(pages)
        if not builds:
            raise ValueError("Inventory contains no supported published releases")
        result.update(
            pages=len(pages),
            inventory_count=sum(map(len, pages)),
            first_page_count=len(pages[0]),
            supported_tags=[f"v{build.version}" for build in builds],
            highest=f"v{builds[-1].version}",
        )
        result["stage"] = "installer_selection"
        with setup_release_pages({BUILD_REPOSITORY: pages[0]}):
            build, url, digest = guacamole_steps.latest_release()
        checksum_url = url + ".sha256"
        result.update(
            selected=f"v{build.version}",
            asset_url=url,
            sha256=digest,
            package=build.package_name,
            version=build.package_version,
            architecture="amd64",
            checksum_url=checksum_url,
        )
        with tempfile.TemporaryDirectory(prefix="basaltwater-guacamole-check-") as directory:
            result["stage"] = "download"
            package = guacamole_steps.download_package(build, url, digest, Path(directory))
            result["downloaded_bytes"] = package.stat().st_size
            result["stage"] = "companion_checksum"
            fields = read_url(checksum_url, 1024).split()
            if fields != [digest.encode("ascii"), build.filename.encode("ascii")]:
                return result | {"error": "Companion checksum or filename does not match the selected asset"}
            result["stage"] = "package_metadata"
            guacamole_steps.validate_package(package, build, "amd64")
        result["download_verified"] = True
        if build != builds[-1]:
            return result | {"stage": "installer_selection", "error": "Installer selected a different published build"}
        return result | {"stage": "complete", "ok": True}
    except HTTPError as error:
        return result | {"error": f"HTTP {error.code}"}
    except (OSError, ValueError, RuntimeError) as error:
        # Report the failing stage without including vendor bodies or local paths.
        return result | {"error": type(error).__name__}


def main() -> int:
    result = verify_release()
    print(json.dumps(result, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

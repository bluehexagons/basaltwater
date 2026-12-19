"""Offline regressions for the release verification used by the daily monitor."""

from __future__ import annotations

import json
from pathlib import Path
import unittest
from unittest.mock import patch
from urllib.parse import quote

from lib.guacamole_config import BUILD_REPOSITORY, GuacamoleBuild
from lib.release_management import RELEASE_PAGE_SIZE
from scripts import check_guacamole_release as monitor


class GuacamoleReleaseMonitorTests(unittest.TestCase):
    def test_only_api_urls_get_the_github_header(self):
        from lib.github_api import GitHubCredential
        import io

        credential = GitHubCredential("GH_TOKEN", "fictional-guacamole-token")

        def api_response(request, *, timeout):
            self.assertEqual(request.get_header("Authorization"), f"Bearer {credential.token}")
            return io.BytesIO(b"[]")

        def checksum_response(request, *, timeout):
            self.assertIsNone(request.get_header("Authorization"))
            return io.BytesIO(b"fixture checksum")

        with (patch("lib.github_api.resolve_github_credential", return_value=credential),
              patch("lib.github_api.open_direct", side_effect=api_response) as api,
              patch.object(monitor, "urlopen", side_effect=checksum_response) as asset):
            self.assertEqual(monitor.release_pages(), [[]])
            self.assertEqual(monitor.read_url("https://github.com/example/project/releases/download/v1/file.sha256", 40),
                             b"fixture checksum")
        api.assert_called_once()
        asset.assert_called_once()

    def check(self, *, later_page: bool = False, checksum_matches: bool = True) -> dict:
        build = GuacamoleBuild("1.20.0-bw2")
        url = f"https://github.com/{BUILD_REPOSITORY}/releases/download/v{build.version}/{quote(build.filename, safe='')}"
        digest = "a" * 64
        release = {"tag_name": f"v{build.version}", "draft": False, "prerelease": False,
                   "assets": [{"name": build.filename, "digest": f"sha256:{digest}", "browser_download_url": url}]}
        pages = [[release]]
        if later_page:
            pages[0].extend({"tag_name": f"v2.0.{version}", "draft": False, "prerelease": False}
                            for version in range(RELEASE_PAGE_SIZE - 1))
            pages.append([{"tag_name": "v1.20.0-bw11", "draft": False, "prerelease": False}])
        checksum_digest = digest if checksum_matches else "b" * 64
        responses = [json.dumps(page).encode("ascii") for page in pages]
        responses.append(f"{checksum_digest}  {build.filename}\n".encode("ascii"))

        def download(_build, _url, _digest, directory: Path) -> Path:
            self.assertEqual((_build, _url, _digest), (build, url, digest))
            package = directory / build.filename
            package.write_bytes(b"synthetic package")
            return package

        with (patch.object(monitor, "read_url", side_effect=responses) as read,
              patch.object(monitor.guacamole_steps, "download_package", side_effect=download),
              patch.object(monitor.guacamole_steps, "validate_package") as validate):
            result = monitor.verify_release()
        self.assertEqual(read.call_args.args[0], url + ".sha256")
        self.assertEqual(read.call_count, len(pages) + 1)
        if checksum_matches:
            package, checked_build, architecture = validate.call_args.args
            self.assertEqual((package.name, checked_build, architecture), (build.filename, build, "amd64"))
            self.assertFalse(package.exists())
        else:
            validate.assert_not_called()
        return result

    def test_verifies_selected_package_and_metadata(self):
        result = self.check()
        self.assertTrue(result["ok"])
        self.assertTrue(result["download_verified"])
        self.assertEqual(result["selected"], result["highest"])

    def test_higher_version_on_later_page_reports_fallback(self):
        result = self.check(later_page=True)
        self.assertFalse(result["ok"])
        self.assertTrue(result["download_verified"])
        self.assertEqual(result["selected"], "v1.20.0-bw2")
        self.assertEqual(result["highest"], "v1.20.0-bw11")

    def test_companion_checksum_mismatch_fails_verification(self):
        result = self.check(checksum_matches=False)
        self.assertFalse(result["ok"])
        self.assertFalse(result["download_verified"])
        self.assertEqual(result["stage"], "companion_checksum")

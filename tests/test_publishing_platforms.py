"""Check when operator-reviewed platform suggestions should stay blank."""

from __future__ import annotations

import unittest

from lib.publishing_platforms import itch_browser_channel, suggest_itch_archive


class PublishingPlatformTests(unittest.TestCase):
    def test_suggests_unique_archives_by_platform_and_edition(self):
        archives = ["game-web-v2.0.zip", "game-demo-html5-v2.0.zip", "game-win64-v2.0.zip", "game-darwin-arm64.tar.gz"]
        for channel, edition, expected in (("web-testing", "full", archives[0]), ("web-testing", "demo", archives[1]),
                                           ("demo-web", "full", archives[1]), ("windows", "full", archives[2]),
                                           ("mac", "full", archives[3]), ("testing", "full", ""), ("win-linux", "full", "")):
            with self.subTest(channel=channel, edition=edition):
                self.assertEqual(suggest_itch_archive("owner/game:" + channel, archives, edition=edition), expected)
        self.assertTrue(itch_browser_channel("owner/game:demo-html5"))
        self.assertFalse(itch_browser_channel("owner/web:testing"))

    def test_leaves_architecture_or_storefront_variants_for_operator(self):
        self.assertEqual(suggest_itch_archive("owner/game:linux", ["linux-arm64.tar.gz", "linux-x64.zip"], edition="full"), "")
        self.assertEqual(suggest_itch_archive("owner/game:web", ["game-demo-web.zip"], edition="full"), "")
        variants = ["game-steam-windows.zip", "game-windows-symbols.zip", "game-windows-server.zip"]
        self.assertEqual(suggest_itch_archive("owner/game:windows", variants, edition="full"), "")
        self.assertEqual(suggest_itch_archive("owner/game:windows", [*variants, "game-windows.zip"], edition="full"), "game-windows.zip")

from __future__ import annotations

import os
import tempfile
import unittest
from unittest.mock import patch

from lib import user_paths


class TestUserPaths(unittest.TestCase):
    def test_effective_home_ignores_the_environment(self) -> None:
        account = type("Account", (), {"pw_dir": "/srv/users/agent"})()
        with patch.dict(os.environ, {"HOME": "/tmp/elsewhere"}), \
                patch("lib.user_paths.pwd.getpwuid", return_value=account):
            self.assertEqual(user_paths.effective_home(), "/srv/users/agent")
        with patch("lib.user_paths.pwd.getpwuid", side_effect=KeyError), \
                self.assertRaisesRegex(RuntimeError, "home"):
            user_paths.effective_home()

    def test_only_the_callers_own_home_is_expanded(self) -> None:
        for path, expected in {
            "~": "/srv/a", "~/work": "/srv/a/work", "~other/work": "~other/work", "/x/~": "/x/~",
        }.items():
            with self.subTest(path=path):
                self.assertEqual(user_paths.expand_home_path(path, "/srv/a"), expected)

    def test_containment_follows_symlinks_and_whole_components(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            home, sibling = os.path.join(root, "home"), os.path.join(root, "home-other")
            os.mkdir(home)
            os.mkdir(sibling)
            os.symlink(sibling, os.path.join(home, "escape"))
            self.assertTrue(user_paths.path_within(home, home))
            self.assertTrue(user_paths.path_within(os.path.join(home, "missing"), home))
            self.assertFalse(user_paths.path_within(sibling, home))
            self.assertFalse(user_paths.path_within(os.path.join(home, "escape", "file"), home))
            self.assertFalse(user_paths.path_within("relative\0", home))


if __name__ == "__main__":
    unittest.main()

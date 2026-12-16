"""OpenCode's update policy is inserted as text so JSONC files keep their comments."""

from __future__ import annotations

import unittest

from lib.opencode_config import add_opencode_auto_update, parse_opencode_config, remove_opencode_auto_update


class OpenCodeUpdatePolicyTests(unittest.TestCase):
    def test_insertion_round_trips_through_comments_and_empty_objects(self):
        for original in ("{}", "{\n}\n", '/* {"update": "x"} */ // {\n{"share": "manual"}',
                         '{\n  // "{"\n  "a": {"b": "}"},\n}\n'):
            with self.subTest(original=original):
                updated = add_opencode_auto_update(original)
                self.assertEqual(parse_opencode_config(updated),
                                 {"update": "auto", **parse_opencode_config(original)})
                self.assertEqual(remove_opencode_auto_update(updated), original)

    def test_missing_file_gets_a_minimal_policy(self):
        for content in (None, "", "\n"):
            with self.subTest(content=content):
                updated = add_opencode_auto_update(content)
                self.assertEqual(parse_opencode_config(updated), {"update": "auto"})
                self.assertEqual(parse_opencode_config(remove_opencode_auto_update(updated)), {})

    def test_existing_policy_or_non_object_is_refused(self):
        for content in ('{"update": "notify"}', "[]", "// only a comment\n"):
            with self.subTest(content=content), self.assertRaises(ValueError):
                add_opencode_auto_update(content)

    def test_removal_ignores_policies_it_did_not_insert(self):
        for content in ('{"share": "manual", "update": "auto"}', '{\n  "update": "notify",\n}',
                        '{"update":"auto"}', "not json"):
            with self.subTest(content=content):
                self.assertIsNone(remove_opencode_auto_update(content))


if __name__ == "__main__":
    unittest.main()

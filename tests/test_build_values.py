from __future__ import annotations

import os
import tempfile
import unittest

from lib.builds.values import (
    REVISION_PATTERN, SHA256_PATTERN, bounded_integer, build_owner, exact_record, file_identity,
    hexadecimal, timestamp,
)


class TestBuildValues(unittest.TestCase):
    def test_owner_is_a_bounded_printable_label(self) -> None:
        for value in ("a", "ci:example/project@main", "a" * 128):
            self.assertEqual(build_owner(value), value)
        for value in ("", "-a", "a" * 129, "a b", "a\n", None, 1):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "Owner"):
                build_owner(value)

    def test_identities_match_completely(self) -> None:
        self.assertEqual(hexadecimal("0f" * 16, "ID"), "0f" * 16)
        self.assertEqual(hexadecimal("0f" * 32, "Digest", SHA256_PATTERN), "0f" * 32)
        for value in ("0f" * 32, "0F" * 16, "0f" * 16 + "\n", b"0f" * 16, None):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "ID must be"):
                hexadecimal(value, "ID")
        self.assertIsNone(REVISION_PATTERN.fullmatch("0" * 39))

    def test_numbers_reject_booleans_and_values_out_of_range(self) -> None:
        self.assertEqual(bounded_integer(1, 1, 3, "Size"), 1)
        self.assertEqual(timestamp(3, "Time"), 3.0)
        for value in (0, 4, True, 1.0, "1"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "Size"):
                bounded_integer(value, 1, 3, "Size")
        for value in (-1, True, float("nan"), float("inf"), 10**400, "1"):
            with self.subTest(value=str(value)[:8]), self.assertRaisesRegex(ValueError, "Time"):
                timestamp(value, "Time")

    def test_records_have_exactly_the_expected_fields(self) -> None:
        self.assertEqual(exact_record({"a": 1}, {"a"}, "plan"), {"a": 1})
        for value in ({}, {"a": 1, "b": 2}, [], None):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "plan"):
                exact_record(value, {"a"}, "plan")

    def test_file_identity_changes_with_the_content(self) -> None:
        with tempfile.NamedTemporaryFile() as target:
            before = file_identity(os.fstat(target.fileno()))
            self.assertEqual(file_identity(os.stat(target.name)), before)
            target.write(b"changed")
            target.flush()
            self.assertNotEqual(file_identity(os.fstat(target.fileno())), before)


if __name__ == "__main__":
    unittest.main()

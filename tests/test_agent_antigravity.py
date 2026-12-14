from __future__ import annotations

import unittest

from lib.antigravity import parse_version


class ParseVersionTests(unittest.TestCase):
    def test_explicit_beats_later_bare_on_same_stream(self) -> None:
        stream = "Antigravity CLI v1.5.30\n2.4.6\n"
        self.assertEqual(parse_version(stream), "1.5.30")

    def test_explicit_on_later_stream_beats_bare_on_earlier_stream(self) -> None:
        stdout = "Welcome\n2.4.6\n"
        stderr = "agy 1.5.30\n"
        self.assertEqual(parse_version(stdout, stderr), "1.5.30")

    def test_explicit_order_first_stream_last_line(self) -> None:
        stdout = "agy 1.0.0\nAntigravity v1.2.3\n"
        stderr = "Antigravity CLI 2.0.0\n"
        self.assertEqual(parse_version(stdout, stderr), "1.2.3")

    def test_bare_fallback_order_first_stream_last_line(self) -> None:
        stdout = "0.9.0\nv1.0.1\n"
        stderr = "2.0.0\n"
        self.assertEqual(parse_version(stdout, stderr), "1.0.1")

    def test_strict_whole_line_and_case_and_metadata(self) -> None:
        self.assertIsNone(parse_version("banner 2.4.6", "Antigravity CLI v1.5.30 extra"))
        self.assertEqual(
            parse_version("  ANTIGRAVITY cli V1.5.30-rc.1+build.42  "),
            "1.5.30-rc.1+build.42",
        )

    def test_none_and_empty_streams(self) -> None:
        self.assertIsNone(parse_version(None, "", "no version here"))


if __name__ == "__main__":
    unittest.main()

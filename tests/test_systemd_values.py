from __future__ import annotations

import unittest

from lib.systemd_values import quote_exec_argument, quote_unit_value


class TestSystemdValues(unittest.TestCase):
    def test_special_characters_stay_literal(self) -> None:
        self.assertEqual(quote_unit_value("/srv/a b"), '"/srv/a b"')
        self.assertEqual(quote_unit_value('50% "x" \\ $HOME'), '"50%% \\"x\\" \\\\ $HOME"')
        self.assertEqual(quote_exec_argument("/srv/$HOME/50%"), '"/srv/$$HOME/50%%"')

    def test_values_cannot_add_lines(self) -> None:
        for value in ("a\nExecStart=/bin/sh", "a\r", "a\0", "a\x7f"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "control characters"):
                quote_unit_value(value)


if __name__ == "__main__":
    unittest.main()

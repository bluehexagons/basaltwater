"""Tests for the setup progress bar."""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from lib.progress import progress_bar


class TestProgressBar(unittest.TestCase):
    def test_zero_progress(self):
        bar = progress_bar(0, 10)
        self.assertIn('0%', bar)

    def test_full_progress(self):
        bar = progress_bar(10, 10)
        self.assertIn('100%', bar)

    def test_half_progress(self):
        bar = progress_bar(5, 10)
        self.assertIn('50%', bar)

    def test_zero_total(self):
        bar = progress_bar(0, 0)
        self.assertIn('0%', bar)


if __name__ == '__main__':
    unittest.main()

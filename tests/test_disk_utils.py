"""Disk accounting contracts use fixed observations, independent of the host."""

from __future__ import annotations

from collections import namedtuple
import unittest
from unittest.mock import patch

from lib import disk_utils as disk


Usage = namedtuple("Usage", "total used free")
MB = 1024 * 1024


class DiskUsageTests(unittest.TestCase):
    @patch("lib.disk_utils.shutil.disk_usage", return_value=Usage(10 * MB, 6 * MB, 4 * MB))
    def test_accounts_for_bytes(self, usage):
        self.assertEqual(disk.get_free_disk_mb("/fixture"), 4)
        self.assertEqual(disk.get_disk_usage_details("/fixture"),
                         {"total_mb": 10, "used_mb": 6, "free_mb": 4, "usage_percent": 60})
        usage.assert_called_with("/fixture")

    def test_unavailable_usage_returns_zero_for_each_reader(self):
        for failure in (OSError("unavailable"), AttributeError("missing fields")):
            with self.subTest(failure=failure), patch("lib.disk_utils.shutil.disk_usage", side_effect=failure):
                self.assertEqual(disk.get_free_disk_mb("/fixture"), 0)
                self.assertEqual(disk.get_disk_usage_details("/fixture"),
                                 {"total_mb": 0, "used_mb": 0, "free_mb": 0, "usage_percent": 0})

    @patch("lib.disk_utils.shutil.disk_usage", return_value=Usage(0, 0, 0))
    def test_empty_device_has_no_percentage(self, _usage):
        self.assertEqual(disk.get_disk_usage_details("/fixture")["usage_percent"], 0)

    def test_reserved_blocks_and_rounding_match_df(self):
        with patch("lib.disk_utils.shutil.disk_usage", return_value=Usage(100 * MB, 75 * MB, 19 * MB)):
            self.assertEqual(disk.get_disk_usage_details("/fixture")["usage_percent"], 80)
        self.assertEqual(disk.filesystem_usage_percent(2**60 + 1, 2**60 - 1), 51)
        self.assertEqual(disk.filesystem_usage_percent(1, -1), 100)
        self.assertEqual(disk.filesystem_usage_percent(0, 1), 0)
        self.assertIsNone(disk.filesystem_usage_percent(0, 0))
        self.assertIsNone(disk.filesystem_usage_percent(-1, 10))

    def test_percentage_uses_bytes_before_rounding_display_values(self):
        for reading, expected in (
            (Usage(120 * MB, 89 * MB + 1, 11 * MB),
             {"total_mb": 120, "used_mb": 89, "free_mb": 11, "usage_percent": 90}),
            (Usage(10 * MB, 9 * MB, 0),
             {"total_mb": 10, "used_mb": 9, "free_mb": 0, "usage_percent": 100}),
        ):
            with self.subTest(reading=reading), patch("lib.disk_utils.shutil.disk_usage", return_value=reading):
                self.assertEqual(disk.get_disk_usage_details("/fixture"), expected)

    @patch("lib.disk_utils.shutil.disk_usage", return_value=Usage(10 * MB, 9 * MB, -MB))
    def test_over_quota_readers_agree_on_zero_free_space(self, _usage):
        self.assertEqual(disk.get_free_disk_mb("/quota"), 0)
        self.assertEqual(disk.get_disk_usage_details("/quota")["free_mb"], 0)

    def test_duration_estimates_include_minimum_and_operation_overhead(self):
        for operation, size, expected in (("sync", 1000, 15), ("scrub", 1000, 30),
                                          ("par2", 1000, 55), ("unknown", 500, 20), ("sync", 0, 6)):
            with self.subTest(operation=operation, size=size):
                self.assertEqual(disk.estimate_operation_duration(operation, size), expected)

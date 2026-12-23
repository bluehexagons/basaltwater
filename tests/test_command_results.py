from __future__ import annotations

from subprocess import CompletedProcess
import unittest

from lib.command_results import command_error


class TestCommandError(unittest.TestCase):
    def test_reports_the_first_output_with_text(self) -> None:
        for stderr, stdout, expected in (
            ("denied\n", "progress", "denied"), (" \n", "progress\n", "progress"),
            ("", "", "unknown error"), (None, None, "unknown error"),
        ):
            with self.subTest(stderr=stderr, stdout=stdout):
                self.assertEqual(command_error(CompletedProcess([], 1, stdout, stderr)), expected)
        self.assertEqual(command_error(CompletedProcess([], 1, "", ""), "exit 1"), "exit 1")


if __name__ == "__main__":
    unittest.main()

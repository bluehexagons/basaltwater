from __future__ import annotations

import unittest

from lib.edit_titles import title_holds


def _clip(at, *keys, text="Final"):
    clip = {"at": at, "frames": 60, "title": {"text": text, "size": 60, "x": 80, "y": 500}}
    if keys:
        clip["transform"] = [[frame, 0, 0, 1280, 720, *opacity] for frame, *opacity in keys]
    return clip


def _review(*clips):
    return title_holds({"tracks": [{"name": "Titles", "clips": clips}], "fps": 60})


class TitleTimingTests(unittest.TestCase):
    def test_fade_endpoints_are_inclusive(self):
        self.assertEqual(_review(_clip(60, (0, 0), (12,), (47, 100), (59, 0))), [
            {"track": "Titles", "text": "Final", "frame": 60, "frames": 60,
             "full_frame": 72, "full_frames": 36, "full_seconds": 0.6}])

    def test_labels_continue_across_a_cut_but_stop_at_a_gap_or_change(self):
        rows = _review(_clip(0, (0, 0), (8,)), _clip(60, (0,), (51,), (59, 0)),
                       _clip(121), _clip(181, text="Next"))
        self.assertEqual([(r["full_frame"], r["full_frames"]) for r in rows], [(8, 104), (121, 60), (181, 60)])

    def test_longest_continuous_run_excludes_dim_and_hidden_frames(self):
        rows = _review(_clip(0, (0,), (16,), (20, 80), (24,)), _clip(60, (0, 99)),
                       _clip(120, (0, 0), (2,), (3, 0)), _clip(200, (0, 0), (50, 98)))
        self.assertEqual([(r["full_frame"], r["full_frames"]) for r in rows], [(24, 36), (None, 0)])
        self.assertEqual(_review({"at": 0, "frames": 60, "source": "wide.mp4"}), [])

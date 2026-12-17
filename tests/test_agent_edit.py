from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

from lib.edit_cli import _check_delivery, _holds, _mix, _review_frames, _selection, build
from lib.edit_plan import load_plan, probe


class EditTest(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.base = Path(root.name)
        self.plan = self.base / "edit.json"
        self.out = self.base / "draft"
        self.movie = "B & W.mp4"
        self.data = {"version": 1, "fps": 60, "height": 720, "tracks": [
            {"name": "Picture", "kind": "video", "clips": [
                {"source": self.movie, "frames": 5, "in": 7},
                {"source": self.movie, "at": 8, "frames": 1}]},
            {"name": "Music", "kind": "audio", "clips": [{"source": "音.wav", "frames": 9}]}],
            "markers": [{"frame": 8, "label": "End"}]}
        (self.base / self.movie).write_bytes(b"0000ftyp00000000")
        (self.base / "音.wav").write_bytes(b"RIFF0000WAVE")
        self.streams = {"audio": {"frames": 9}, "video": {"frames": 12}}

    def run_edit(self, **options):
        self.plan.write_text(json.dumps(self.data))
        with patch("lib.edit_plan.probe", return_value=self.streams):
            return build(str(self.plan), str(self.out), **options)

    def test_portable_sequence(self):
        self.assertTrue(self.run_edit()["ok"])
        doc = ET.parse(self.out / "draft.kdenlive")
        self.assertEqual(doc.find("profile").get("frame_rate_num"), "60")
        self.assertEqual(doc.find("tractor[@id='project']").get("out"), "8")
        self.assertEqual(len(doc.findall("playlist[@id='main_bin']/entry")), 3)
        self.assertEqual(doc.find("playlist[@id='main_bin']/property[@name='xml_retain']").text, "1")
        cuts = doc.findall("playlist[@id='playlist1_0']/entry")
        self.assertEqual([(e.get("in"), e.get("out")) for e in cuts], [("7", "11"), ("0", "0")])
        self.assertEqual(doc.find(".//blank").get("length"), "3")
        self.assertEqual(doc.find("tractor[@id='tractor0']/track").get("hide"), "video")
        self.assertEqual(doc.find("tractor[@id='tractor1']/track").get("hide"), "audio")
        self.assertEqual(json.loads((self.out / "markers.json").read_text())[0]["pos"], 8)
        self.assertEqual(len(list((self.out / "media").iterdir())), 2)
        self.assertFalse(self.run_edit()["ok"])
        self.plan = self.out / "edit.json"
        self.assertEqual(load_plan(self.plan)["tracks"][0]["clips"][0]["name"], self.movie)
        with patch("lib.edit_plan.probe", return_value=self.streams):
            self.assertTrue(build(str(self.plan), str(self.base / "recut"))["ok"])
        recut = ET.parse(self.base / "recut" / "draft.kdenlive")
        self.assertEqual(recut.find("chain[@id='bin4']/property[@name='kdenlive:clipname']").text, self.movie)

    def test_dense_plan_preserves_all_cuts_and_still_checks_duration(self):
        clips = [{"source": self.movie, "frames": 2} for _ in range(512)]
        self.data["tracks"][0]["clips"] = clips
        self.assertTrue(self.run_edit()["ok"])
        doc = ET.parse(self.out / "draft.kdenlive")
        self.assertEqual(len(doc.findall("playlist[@id='playlist1_0']/entry")), len(clips))
        portable = load_plan(self.out / "edit.json")
        self.assertEqual(portable["tracks"][0]["clips"][-1]["at"], 1022)
        clips[-1]["at"] = self.data["fps"] * 600 - 1
        self.plan.write_text(json.dumps(self.data))
        with self.assertRaisesRegex(ValueError, "600 seconds"):
            load_plan(self.plan)

    def test_one_name_per_source(self):
        clips = self.data["tracks"][0]["clips"]
        clips[0]["name"], clips[1]["name"] = "First", "Second"
        self.assertIn("one bin name", self.run_edit()["error"])

    def test_effects_follow_trims_and_only_the_assigned_cut(self):
        self.data["tracks"][0]["clips"][0].update(
            transform=[[0, -320, 0, 1280, 720], [3, 0, 0, 1280, 720]],
            crop=[[0, 0, 0, 640, 720], [1, 0, 0, 800, 720]])
        self.assertTrue(self.run_edit()["ok"])
        doc = ET.parse(self.out / "draft.kdenlive")
        first, second = doc.findall("playlist[@id='playlist1_0']/entry")
        effects = first.findall("filter")
        self.assertEqual([e.find("property[@name='mlt_service']").text for e in effects], ["qtblend", "qtcrop"])
        self.assertEqual([e.attrib for e in effects], [{"in": "7", "out": "11"}] * 2)
        self.assertEqual(effects[0].find("property[@name='rect']").text, "0=-320 0 1280 720 1;3=0 0 1280 720 1")
        self.assertIsNone(second.find("filter"))
        plan = load_plan(self.out / "edit.json")
        self.assertEqual(_review_frames(plan), [0, 1, 2, 3, 4, 8])

    def test_invalid_effects(self):
        base = self.data["tracks"][0]["clips"][0]
        key = [0, 0, 0, 1280, 720]
        for effect in ({"crop": []}, {"transform": None}, {"crop": [key, key]}, {"crop": [key[:4]]},
                       {"crop": [key + [50]]}, {"transform": [key + [101]]}, {"transform": [key + [-1]]},
                       {"transform": [key + [True]]}, {"transform": [key + [0.5]]},
                       {"crop": [[0, 1, 0, 1280, 720]]}, {"crop": [[0, 0, 0, 0, 720]]},
                       {"transform": [[1, 0, 0, 1280, 720]]}, {"transform": [key, [5, 0, 0, 1280, 720]]},
                       {"transform": [[0, 0, 0, 1280, 721]]}, {"transform": [[0, True, 0, 1280, 720]]}):
            self.data["tracks"][0]["clips"][0] = base | effect
            self.assertEqual(self.run_edit()["effect"], "none")
        self.data["tracks"][0]["clips"][0] = base
        self.data["tracks"][1]["clips"][0]["crop"] = [key]
        self.assertEqual(self.run_edit()["effect"], "none")

    def test_backdrop_blur_precedes_layout_and_preserves_the_other_trim(self):
        self.data["tracks"][0]["clips"][0].update(blur=14, crop=[[0, 0, 0, 640, 720]])
        self.assertTrue(self.run_edit()["ok"])
        first, second = ET.parse(self.out / "draft.kdenlive").findall("playlist[@id='playlist1_0']/entry")
        blur, crop = first.findall("filter")
        self.assertEqual(blur.attrib, {"in": "7", "out": "11"})
        self.assertEqual(blur.find("property[@name='kdenlive_id']").text, "avfilter.gblur")
        for key in ("av.sigma", "av.sigmaV"):
            self.assertEqual(blur.find(f"property[@name='{key}']").text, "14")
        self.assertEqual(crop.find("property[@name='mlt_service']").text, "qtcrop")
        self.assertIsNone(second.find("filter"))
        self.assertEqual(load_plan(self.out / "edit.json")["tracks"][0]["clips"][0]["blur"], 14)

    def test_blur_requires_a_bounded_video_source_setting(self):
        for track, value in [(0, True), (0, 0), (0, 101), (0, 1.5), (0, "4"), (1, 4)]:
            clip = self.data["tracks"][track]["clips"][0]
            clip["blur"] = value
            self.assertEqual(self.run_edit()["effect"], "none")
            del clip["blur"]

    @patch("lib.edit_plan.command")
    def test_still_is_decoded_once_and_remains_an_image_in_the_bin(self, command):
        (self.base / "mark.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
        self.data["tracks"].append({"kind": "video", "name": "Logo", "clips": [
            {"source": "mark.png", "frames": 2}, {"source": "mark.png", "at": 5, "frames": 4}]})
        self.assertTrue(self.run_edit()["ok"])
        command.assert_called_once()
        self.assertIn("png_pipe", command.call_args.args[0])
        doc = ET.parse(self.out / "draft.kdenlive")
        mark = doc.find("producer[@id='bin6']")
        self.assertEqual(mark.find("property[@name='mlt_service']").text, "qimage")
        self.assertEqual(mark.find("property[@name='kdenlive:producer_type']").text, "5")
        self.assertEqual(mark.find("property[@name='resource']").text, "media/003.png")

    def test_review_samples_include_markers_and_merge_duplicate_frames(self):
        self.data["markers"].append({"frame": 1, "label": "Action"})
        self.plan.write_text(json.dumps(self.data))
        self.assertEqual(_review_frames(load_plan(self.plan)), [0, 1, 2, 4, 8])

    def test_dense_marker_selection_balances_the_filter_expression(self):
        samples = list(range(36000))
        select = _selection(samples)
        self.assertTrue(select.startswith("(((("))
        self.assertEqual(select.replace("(", "").replace(")", "").split("+"), [f"eqn,{n}" for n in samples])
        self.assertEqual(_selection([42]), "eq(n,42)")

    def test_large_review_keeps_the_filter_out_of_the_argument_list(self):
        samples = list(range(12000))
        script = None

        def command(args, **options):
            nonlocal script
            if args[-1].endswith(".png"):
                script = Path(args[args.index("-/filter:v") + 1])
                self.assertIn(_selection(samples), script.read_text())
                self.assertLess(sum(map(len, args)), 4096)
                raise RuntimeError("stop after reading graph")
            return ""

        streams = {"video": {"frames": 12000, "width": 1280, "height": 720}}
        self.data["tracks"] = self.data["tracks"][:1]
        self.data["tracks"][0]["clips"] = [{"source": self.movie, "frames": 3} for _ in range(4000)]
        with patch("lib.edit_cli.command", side_effect=command), patch("lib.edit_cli.probe", return_value=streams):
            self.assertIn("stop after reading graph", self.run_edit(render=True)["error"])
        self.assertFalse(script.exists())

    def test_invalid_plans(self):
        for change in ({"fps": True}, {"version": 2}, {"extra": 1}, {"markers": [{"frame": 9, "label": "after"}]},
                       {"tracks": []}, {"markers": None}):
            self.plan.write_text(json.dumps(self.data | change))
            with self.assertRaises(ValueError):
                load_plan(self.plan)
        self.plan.write_text('{"fps":25,"fps":30}')
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            load_plan(self.plan)
        self.data["tracks"][0]["clips"][1]["at"] = 4
        self.assertEqual(self.run_edit()["effect"], "none")

    def test_short_source(self):
        self.streams["video"]["frames"] = 11
        self.assertEqual(self.run_edit()["stage"], "media")
        self.assertFalse((self.out / "draft.kdenlive").exists())

    def test_editable_title_is_an_embedded_bin_clip(self):
        title = {"text": "Cut <B> & C", "x": 50, "y": 300, "size": 60, "color": "#eeccaa", "bold": True}
        self.data["tracks"].append({"kind": "video", "name": "Titles",
                                    "clips": [{"at": 1, "frames": 8, "title": title,
                                               "transform": [[0, 0, 0, 640, 360]]}]})
        self.assertTrue(self.run_edit()["ok"])
        doc = ET.parse(self.out / "draft.kdenlive")
        source = doc.find("producer[@id='bin6']/property[@name='xmldata']")
        content = ET.fromstring(source.text).find(".//content")
        self.assertEqual(content.text, title["text"])
        self.assertEqual(content.get("font-color"), "238,204,170,255")
        self.assertEqual(content.get("font-weight"), "75")
        self.assertEqual(content.get("font"), "DejaVu Sans")
        self.assertIsNotNone(doc.find("playlist[@id='main_bin']/entry[@producer='bin6']"))
        self.assertEqual(doc.find("playlist[@id='playlist2_0']/entry").get("out"), "7")
        self.assertIsNotNone(doc.find("playlist[@id='playlist2_0']/entry/filter"))
        for change in ({"x": 1280}, {"color": "#bad"}, {"size": 0}, {"bold": 1}, {"font": " "}, {"font": 2}):
            self.data["tracks"][-1]["clips"][0]["title"] = title | change
            self.assertEqual(self.run_edit()["effect"], "none")

    def test_title_opacity_follows_motion_and_font_survives_recut(self):
        keys = [[0, -20, 0, 1280, 720, 0], [2, -5, 0, 1280, 720, 85], [5, 0, 0, 1280, 720]]
        title = {"text": "Final", "x": 60, "y": 420, "size": 55, "font": "Noto Sans"}
        self.data["tracks"].append({"kind": "video", "name": "Title",
                                    "clips": [{"at": 1, "frames": 8, "title": title, "transform": keys}]})
        self.assertTrue(self.run_edit()["ok"])
        doc = ET.parse(self.out / "draft.kdenlive")
        source = doc.find("producer[@id='bin6']/property[@name='xmldata']")
        self.assertEqual(ET.fromstring(source.text).find(".//content").get("font"), "Noto Sans")
        rect = doc.find("playlist[@id='playlist2_0']/entry/filter/property[@name='rect']")
        self.assertEqual(rect.text, "0=-20 0 1280 720 0;2=-5 0 1280 720 0.85;5=0 0 1280 720 1")
        portable = load_plan(self.out / "edit.json")["tracks"][-1]["clips"][0]
        self.assertEqual(portable["transform"], keys)
        self.assertEqual(portable["title"], title)

    def test_missing_stream(self):
        del self.streams["audio"]
        self.assertIn("lacks audio", self.run_edit()["error"])

    def test_wrong_rate(self):
        spec = {"codec_type": "video", "duration_ts": 120, "time_base": "1/60",
                "avg_frame_rate": "60/1", "r_frame_rate": "60/1"}
        metadata = json.dumps({"streams": [spec]})
        timing = "".join(f"{n},1\n" for n in range(120))
        with patch("lib.edit_plan.command", side_effect=[metadata, timing, metadata]):
            self.assertEqual(probe(self.plan, 60)["video"]["frames"], 120)
            with self.assertRaises(ValueError):
                probe(self.plan, 30)

    def test_rounded_mp4_end_requires_all_video_packets_and_never_extends_audio(self):
        # A millisecond edit list reports 1.333 s for 80 frames at 60 Hz.
        video = {"codec_type": "video", "duration_ts": 20475, "time_base": "1/15360",
                 "avg_frame_rate": "60/1", "r_frame_rate": "60/1"}
        audio = {"codec_type": "audio", "duration_ts": 63999, "time_base": "1/48000"}
        metadata = json.dumps({"streams": [video, audio]})
        packets = [f"{n * 256},256" for n in range(80)]
        with patch("lib.edit_plan.command", side_effect=[metadata, "\n".join(packets)]):
            streams = probe(self.plan, 60)
            self.assertEqual(streams["video"]["frames"], 80)
            self.assertEqual(streams["audio"]["frames"], 79)
        with patch("lib.edit_plan.command", side_effect=[metadata, "\n".join(packets[:-1])]):
            with self.assertRaisesRegex(ValueError, "packet count"):
                probe(self.plan, 60)

    def test_timestamps_in_presentation_order_and_tick_rounding(self):
        spec = {"codec_type": "video", "duration_ts": 50, "time_base": "1/1000",
                "avg_frame_rate": "60/1", "r_frame_rate": "60/1"}
        metadata = json.dumps({"streams": [spec]})
        for packets in ("0,17\n33,17\n17,16", "0,17\n17,16\n33,17"):
            with patch("lib.edit_plan.command", side_effect=[metadata, packets]):
                self.assertEqual(probe(self.plan, 60)["video"]["frames"], 3)
        for packets in ("0,21\n21,12\n33,17", "0,17\n17,16\n17,17", "0,17\n17,16",
                        "1,16\n17,16\n33,17", "0,17\n17,16\n33,18", "0,17\n17,N/A\n33,17"):
            with patch("lib.edit_plan.command", side_effect=[metadata, packets]), self.assertRaises(ValueError):
                probe(self.plan, 60)

    def test_holds_include_end_of_video(self):
        events = ("frame:12\nlavfi.freezedetect.freeze_start=0.1\n"
                  "lavfi.freezedetect.freeze_end=0.3\nlavfi.freezedetect.freeze_start=0.8\n")
        with patch("lib.edit_cli.command", return_value=events):
            self.assertEqual(_holds(self.plan, 60, 60), [{"frame": 6, "frames": 12}, {"frame": 48, "frames": 12}])

    def test_delivery_requires_1080p60_and_audio(self):
        self.assertIn("1080p60", self.run_edit(delivery=True)["error"])
        self.data["height"] = 1080
        self.data["fps"] = 30
        self.assertIn("1080p60", self.run_edit(delivery=True)["error"])
        self.data["fps"] = 60
        self.data["tracks"].pop()
        self.assertIn("audio", self.run_edit(delivery=True)["error"])
        self.assertFalse(self.out.exists())

    @patch("lib.edit_cli.run_captured")
    def test_review_distinguishes_silence_from_missing_audio_measurements(self, capture):
        capture.return_value.returncode = 0
        capture.return_value.stderr = ("[Parsed_astats_0] Overall\n[Parsed_astats_0] Peak level dB: -inf\n"
                                       "  I: -70.0 LUFS\n  Peak: -inf dBFS\nsilence_start: 0\n")
        mix = _mix(self.out / "preview.mp4", 3)
        self.assertIsNone(mix["estimated_true_peak_dbfs"])
        self.assertEqual(mix["silence_intervals"], [{"start_seconds": 0, "end_seconds": 3}])
        capture.return_value.stderr = ""
        with self.assertRaisesRegex(RuntimeError, "missing"):
            _mix(self.movie, 1)
        capture.return_value.returncode = 1
        with self.assertRaisesRegex(RuntimeError, "failed"):
            _mix(self.movie, 1)

    @patch("lib.edit_cli.run_captured")
    def test_delivery_renders_from_project_and_checks_color(self, capture):
        capture.return_value.returncode = 0
        capture.return_value.stderr = ("[Parsed_astats_0] Overall\n[Parsed_astats_0] Peak level dB: -2.8\n"
                                       "  I: -18.5 LUFS\n  LRA: 4.0 LU\n  Peak: -1.8 dBFS\n")
        self.data["height"] = 1080
        streams = {
            "video": {"frames": 9, "width": 1920, "height": 1080, "codec_name": "h264", "profile": "High",
                      "pix_fmt": "yuv420p", "color_range": "tv", "color_space": "bt709", "color_transfer": "bt709",
                      "color_primaries": "bt709", "field_order": "progressive"},
            "audio": {"frames": 9, "codec_name": "aac", "profile": "LC", "sample_rate": "48000", "channels": 2},
        }

        def command(args, **options):
            if "--render" in args:
                home = Path(options["env"]["XDG_DATA_HOME"])
                profile = ET.parse(home / "kdenlive/export/customprofiles.xml").find("profile")
                self.assertEqual(profile.get("name"), args[args.index("--render-preset") + 1])
                self.assertIn("vb=20M", profile.get("args"))
                self.assertIn("colorspace=709", profile.get("args"))
                self.assertEqual(args[-2:], [str(self.out / "draft.kdenlive"), str(self.out / "delivery.mp4")])
                Path(args[-1]).touch()
            elif args[-1].endswith(".png"):
                (self.out / "cuts-01.png").touch()
            return ""

        with patch("lib.edit_cli.command", side_effect=command), patch("lib.edit_cli.probe", return_value=streams):
            result = self.run_edit(delivery=True)
        self.assertTrue(result["ok"] and result["delivery"] and result["rendered"] and result["verified"])
        self.assertIn(str(self.out / "delivery.mp4"), capture.call_args.args[0])
        mix = json.loads((self.out / "review.json").read_text())["mix"]
        self.assertEqual(mix["estimated_true_peak_dbfs"], -1.8)
        self.assertEqual(mix["integrated_lufs"], -18.5)
        self.assertEqual(mix["loudness_range_lu"], 4.0)
        self.assertFalse((self.out / "preview.mp4").exists())
        streams["video"]["color_space"] = "gbr"
        with self.assertRaisesRegex(RuntimeError, "color_space"):
            _check_delivery(streams)

    def test_mix_requires_audio_and_a_separate_export(self):
        for export in ("delivery", "render"):
            self.assertEqual(self.run_edit(mix_only=True, **{export: True})["effect"], "none")
        self.data["tracks"].pop()
        self.assertIn("audio", self.run_edit(mix_only=True)["error"])
        self.assertFalse(self.out.exists())

    @patch("lib.edit_cli.command")
    @patch("lib.edit_cli._mix", return_value={"integrated_lufs": -15.3})
    @patch("lib.edit_cli.probe")
    def test_mix_uses_verified_timeline_and_checks_encoded_audio(self, probe_mix, measure, command):
        audio = {"frames": 9, "codec_name": "aac", "profile": "LC", "sample_rate": "48000", "channels": 2}
        probe_mix.return_value = {"audio": audio}
        result = self.run_edit(mix_only=True)
        self.assertTrue(result["ok"] and result["mix_only"] and result["verified"])
        self.assertFalse(result["rendered"] or result["delivery"])
        verify, mix = command.call_args_list
        self.assertIn("--verify-file", verify.args[0])
        self.assertEqual(mix.args[0][:5], ["melt", "-silent", verify.args[0][-1], "-consumer", "avformat:mix.m4a"])
        self.assertEqual(mix.kwargs["cwd"], str(self.out))
        self.assertIn("video_off=1", mix.args[0])
        self.assertIn("ab=384k", mix.args[0])
        measure.assert_called_once_with(self.out / "mix.m4a", 9 / 60)
        report = json.loads((self.out / "review.json").read_text())
        self.assertEqual(report, {"markers": self.data["markers"], "streams": {"audio": audio},
                                  "mix": {"integrated_lufs": -15.3}})
        for i, streams in enumerate(({}, {"audio": audio | {"frames": 5}}, {"audio": audio | {"channels": 1}},
                                     {"audio": audio, "video": {}})):
            self.out = self.base / f"bad-mix-{i}"
            probe_mix.return_value = streams
            self.assertEqual(self.run_edit(mix_only=True)["stage"], "review")
        measure.assert_called_once()

    @patch("lib.edit_cli.command", side_effect=RuntimeError("verification failed"))
    def test_failed_verification_preserves_project(self, command):
        result = self.run_edit(render=True)
        self.assertFalse(result["ok"])
        self.assertEqual(result["stage"], "editor")
        self.assertEqual(len(result["artifacts"]), 3)
        command.assert_called_once()
        self.assertIn("--verify-file", command.call_args.args[0])
        env = command.call_args.kwargs["env"]
        self.assertEqual(env["TMPDIR"], env["HOME"])
        self.assertFalse(Path(env["TMPDIR"]).exists())

    @patch("lib.edit_cli.command")
    @patch("lib.edit_cli.probe", return_value={"video": {"frames": 8, "width": 1280, "height": 720}})
    def test_render_must_retain_frame_count(self, _probe, command):
        result = self.run_edit(render=True)
        self.assertEqual(result["stage"], "review")
        self.assertFalse(result["ok"])
        self.assertEqual(command.call_count, 2)

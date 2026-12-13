import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).parents[1] / "companion"))
import overdrive as od
import server
from creative_edit import _audio_filter, direct, enabled, prepare_creative_clips, time_knots
from engine import Clip, probe, run
from music_analysis import BeatGrid, analyze_music
from transition_edit import TRANSITIONS, plan_transitions, transition_frame


def grid(band=0):
    beats = [i / 2 for i in range(33)]
    attacks = [(i / 4, *[float(b == band) for b in range(3)]) for i in range(1, 64)]
    return BeatGrid(beats, bars=beats[::4], phrases=(4., 8., 12.), tempo=120,
                    energy=[(0, .13), (4, .96), (8, .82), (12, .95)],
                    strengths=[(t, 1) for t in beats], transients=attacks)


def shots():
    return [Clip(i, f"{i}.mp4", 0, 1., i, 0, None, True) for i in range(16)]


OPTIONS = dict(style="overdrive", randomSeed=42)
CUE = dict(peak=.5, motion=1., sharpness=60, direction=1, luma=105)


class OverdriveTests(unittest.TestCase):
    def test_long_pulse_keeps_every_beat_and_updates_bar_clock(self):
        sr = 11025
        audio = np.zeros(sr * 125, np.float32)
        t = np.arange(1000) / sr
        kick = np.sin(2 * np.pi * 114 * t) * np.exp(-t * 59)
        for at in np.arange(.5, 125., .5):
            pos = round(at * sr)
            audio[pos:pos+len(t)] = kick
        analyzed = analyze_music("song", 3, 128, lambda *a, **kw: (audio.tobytes(), ""))
        score = od.align_beats(analyzed)
        self.assertAlmostEqual(score.tempo, 120, delta=.1)
        np.testing.assert_allclose(score, np.arange(0., 125.1, .5), atol=.012)
        self.assertTrue(set(score.phrases).issubset(score.bars))
        self.assertTrue(set(score.bars).issubset(score))

    def test_variable_tempo_and_off_grid_hits_remain_local(self):
        beats = BeatGrid([0, .5, 1., 1.4, 1.8, 2.1], bars=[1.], phrases=[1.], sections=[1.],
                         strengths=[(1., .8)], transients=[(.53, 1, 0, 0), (.78, 0, 0, 1),
                         (1.025, 1, 0, 0), (1.42, 0, 1, 0)])
        aligned = od.align_beats(beats)
        self.assertEqual([0, .53, 1.025, 1.42, 1.8, 2.1], aligned)
        self.assertEqual((1.025,), aligned.bars)
        self.assertEqual(aligned.bars, aligned.phrases)
        self.assertEqual(aligned.bars, aligned.sections)
        self.assertEqual(.8, aligned.strength_at(1.025))
        self.assertEqual(2, od.Score(aligned).between(.7, .8)[0][2])
        self.assertEqual(.5, beats[1])

    def test_silence_and_breakdowns_have_room(self):
        silent = BeatGrid([0, .5, 1], energy=[(0., 0.)])
        self.assertEqual([], od.Score(silent).hits)
        self.assertEqual([], od.musical_cuts(silent, OPTIONS, .5))
        cuts = od.musical_cuts(grid(), OPTIONS, .5)
        self.assertLess(sum(t < 4 for t in cuts), sum(4 <= t < 8 for t in cuts))
        self.assertIn(4., cuts)
        self.assertTrue(all(b - a >= .5 for a, b in zip(cuts, cuts[1:])))

    @patch("creative_edit.analyze_shot", return_value=CUE)
    def test_director_uses_bands_seed_and_all_switches(self, _):
        def get(band=0, **extra):
            return direct(shots(), grid(band), {**OPTIONS, **extra})[1]
        first = get()
        json.dumps(first, allow_nan=False)
        self.assertEqual(first, get())
        self.assertNotEqual(first, get(randomSeed=300))
        sequence = lambda plans: [e["effect"] for p in plans for e in p["events"]]
        self.assertNotEqual(sequence(first), sequence(get(2)))
        self.assertTrue(all(a != b for a, b in zip(sequence(first), sequence(first)[1:])))
        self.assertGreater(len(sequence(first)), len(shots()))
        self.assertNotEqual(first[3]["grade"], first[4]["grade"])
        for key in od.LOOKS:
            restricted = get(**{key: False})
            self.assertNotIn(key, sequence(restricted))
            if key == "phraseGrades":
                self.assertFalse(any("grade" in p for p in restricted))
        for style in ("cinematic", "high-energy", "rhythmic-polish"):
            self.assertTrue(all("events" not in p and "grade" not in p for p in get(style=style)))
            self.assertFalse(any(enabled(dict(style=style), key) for key in od.LOOKS + od.WIPES))

    def test_grid_has_one_accent_leader_and_no_underlay_hits(self):
        clips = [Clip(i, "scene", 0, 16, 0, i, None, True, layout_role="grid", mirrored=i == 1,
                      underlay=i == 3) for i in range(4)]
        plans = [{} for _ in clips]
        od.assign(clips, plans, grid(), OPTIONS)
        self.assertFalse(plans[1]["events"] or plans[3]["events"])
        accents = [e["at"] for p in plans for e in p["events"]]
        self.assertTrue(accents)
        self.assertEqual(len(accents), len(set(accents)))

    def test_all_filters_and_palettes_change_pixels_and_release(self):
        for w, h in ((160, 90), (90, 160)):
            frame = np.random.default_rng(44).integers(0, 256, (h, w, 3), dtype=np.uint8)
            for key in od.LOOKS[1:]:
                event = dict(effect=key, at=.1, length=.3, amount=1, direction=-1)
                plan = dict(strength=1.3, events=[event])
                out = od.finish_frame(frame, plan, .16, .42, np.roll(frame, 5, axis=0))
                self.assertEqual((out.shape, out.dtype), (frame.shape, np.uint8))
                self.assertGreater(cv2.absdiff(out, frame).mean(), 1, key)
                for t in (0, .5):
                    np.testing.assert_array_equal(od.finish_frame(frame, plan, t, .42, None), frame)
            for palette in od.PALETTES:
                out = od.apply_grade(frame, palette, 1)
                self.assertGreater(cv2.absdiff(frame, out).mean(), 1)
                for neutral in (0, 255):
                    blank = np.full_like(frame, neutral)
                    np.testing.assert_array_equal(blank, od.apply_grade(blank, palette, 1.3))

    def test_wipes_have_exact_endpoints_and_visible_motion(self):
        a = np.random.default_rng(43).integers(0, 256, (95, 146, 3), dtype=np.uint8)
        b = cv2.flip(a, -1)
        for key in od.WIPES:
            for direction in (-1, 1):
                plan = dict(family=key, direction=direction, strength=1.)
                np.testing.assert_array_equal(a, transition_frame(a, b, 0, plan))
                np.testing.assert_array_equal(b, transition_frame(a, b, 1, plan))
                mid = transition_frame(a, b, .5, plan)
                self.assertEqual((a.shape, a.dtype), (mid.shape, mid.dtype))
                self.assertGreater(min(cv2.absdiff(mid, ref).mean() for ref in (a, b)), 2., key)

    def test_transition_windows_obey_switches_bounds_and_spacing(self):
        options = {**OPTIONS, **dict.fromkeys(TRANSITIONS + od.WIPES, False)}
        self.assertEqual([], plan_transitions(shots(), grid(), options, 30))
        for fps in (24, 30, 60):
            for key in od.WIPES:
                plans = plan_transitions(shots(), grid(), {**options, key: True}, fps)
                self.assertEqual({key}, {p["family"] for p in plans})
                end = -1
                for p in plans:
                    self.assertGreater(p["startFrame"], end)
                    end = p["startFrame"] + p["frames"]
                    self.assertLessEqual(end, 16 * fps)

    def test_audio_map_coalesces_constant_speed_but_keeps_holds(self):
        straight = time_knots(2, [], CUE, {}, None)
        self.assertEqual(1, _audio_filter(straight).count("atempo="))
        held = time_knots(2, [], CUE, {}, "freezeAccents")
        self.assertIn("anullsrc", _audio_filter(held))

    def test_real_encoded_audio_mode_and_frame_count(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "source.mp4"
            run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x90:r=30:d=2",
                 "-f", "lavfi", "-i", "sine=frequency=470:duration=2", "-c:v", "libx264", "-c:a", "aac", str(source)])
            clip = Clip(1, str(source), .25, 1, 6, 0, None, False)
            clips, plans = direct([clip], grid(), OPTIONS)
            self.assertTrue(plans[0]["events"])
            for mode in ("all", "mixed", "muted"):
                result = prepare_creative_clips(clips, plans, dict(OPTIONS, sourceAudio=mode),
                                                Path(folder) / mode, 30, threading.Event(), lambda *_: None)
                streams = {s["codec_type"]: s for s in probe(result[0].path)["streams"]}
                self.assertEqual(mode == "all", "audio" in streams)
                self.assertEqual(30, int(streams["video"]["nb_frames"]))
                if "audio" in streams:
                    self.assertAlmostEqual(1., float(streams["audio"]["duration"]), delta=.04)

    def test_startup_check_skips_busy_resolve_and_catches_unavailable_api(self):
        with server.RENDER_LOCK, patch.object(server, "health", side_effect=AssertionError("Busy renderer")):
            server.check_before_animation(False)
        with patch.object(server, "health", return_value={"ok": False, "error": "Unavailable"}):
            with self.assertRaisesRegex(RuntimeError, "Unavailable"):
                server.check_before_animation(True)

    def test_cold_start_does_not_apply_codec_to_placeholder_project(self):
        manager = Mock()
        placeholder = manager.GetCurrentProject.return_value
        placeholder.GetCurrentRenderFormatAndCodec.return_value = {"format": "unknown", "codec": ""}
        placeholder.GetTimelineCount.return_value = 0
        with patch.object(server, "connect") as connect, patch.object(server, "select_render_profile") as select:
            connect.return_value.GetProjectManager.return_value = manager
            server.check_render_codec({"options": {"outputCodec": "h264"}})
        select.assert_called_once_with(manager.CreateProject.return_value, "h264")
        placeholder.SetCurrentRenderFormatAndCodec.assert_not_called()
        manager.CloseProject.assert_called_once_with(manager.CreateProject.return_value)
        manager.DeleteProject.assert_called_once_with(manager.CreateProject.call_args.args[0])

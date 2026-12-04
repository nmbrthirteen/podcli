import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock


ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BACKEND_ROOT = os.path.join(ROOT, "backend")
if BACKEND_ROOT not in sys.path:
    sys.path.insert(0, BACKEND_ROOT)

from services import clip_generator as cg


class ClipGeneratorTests(unittest.TestCase):
    def setUp(self):
        self._orig_remotion_available = cg._remotion_available
        cg._remotion_available = None

    def tearDown(self):
        cg._remotion_available = self._orig_remotion_available

    def _fake_exists(self, real_exists):
        def _exists(path):
            if path.endswith(os.path.join("remotion", "render.mjs")):
                return True
            if path.endswith(os.path.join("remotion-bundle", "index.html")):
                return True
            return real_exists(path)
        return _exists

    def _fake_popen(self, returncode=0, stdout="", stderr="", timeout=None):
        proc = mock.Mock()
        proc.stdout = io.StringIO(stdout)
        proc.stderr = io.StringIO(stderr)
        proc.returncode = returncode
        if timeout is not None:
            proc.wait.side_effect = [subprocess.TimeoutExpired(cmd=["node"], timeout=timeout), None]
        else:
            proc.wait.return_value = returncode
        return proc

    def test_kept_caption_overlay_path_matches_remotion_contract(self):
        with tempfile.TemporaryDirectory() as td:
            output_path = os.path.join(td, "captioned.mp4")
            expected = cg._kept_caption_overlay_path(output_path)
            self.assertTrue(expected.endswith("_captions.mov"))
            self.assertIn("captioned", expected)

    def _render_args(self, **kwargs):
        """The argv one Remotion render was invoked with."""
        real_exists = os.path.exists

        with tempfile.TemporaryDirectory() as td:
            video_path = os.path.join(td, "video.mp4")
            output_path = os.path.join(td, "captioned.mp4")
            logo_path = os.path.join(td, "logo.png")
            for path in (video_path, logo_path):
                with open(path, "wb"):
                    pass

            with mock.patch.object(cg.os.path, "exists", side_effect=self._fake_exists(real_exists)), \
                 mock.patch.object(cg.shutil, "which", return_value="/usr/bin/node"), \
                 mock.patch("subprocess.Popen", side_effect=lambda *a, **kw: self._fake_popen()) as mock_run:
                cg._render_with_remotion(
                    video_path=video_path,
                    words=[{"word": "hello", "start": 0.0, "end": 0.5}],
                    output_path=output_path,
                    logo_path=logo_path,
                    **kwargs,
                )

            for call in mock_run.call_args_list:
                argv = call.args[0] if call.args else call.kwargs.get("args", [])
                if any(str(part).endswith("render.mjs") for part in argv):
                    return [str(part) for part in argv]
        return []

    def test_logo_reaches_the_renderer_whatever_the_caption_style(self):
        """A logo belongs to the show, not to one caption style.

        `--logo` was accepted, resolved and then dropped for every style except
        branded, so three of the four rendered no watermark at all.
        """
        for style in ("branded", "hormozi", "karaoke", "subtle"):
            argv = self._render_args(caption_style=style)
            self.assertIn("--logo", argv, f"{style} lost the logo")

    def _render_words(self, **kwargs):
        """The words one Remotion render was handed."""
        return self._render_payload(**kwargs).get("words")

    def _render_payload(self, **kwargs):
        """The words payload one Remotion render was handed.

        Read inside the call: the file is written next to the output and the
        temporary directory holding it is gone by the time the helper returns.
        """
        real_exists = os.path.exists
        seen = {}

        def capture(argv, *a, **kw):
            args = [str(part) for part in argv]
            if "--words" in args:
                with open(args[args.index("--words") + 1]) as fh:
                    seen.update(json.load(fh))
            return self._fake_popen()

        with tempfile.TemporaryDirectory() as td:
            video_path = os.path.join(td, "video.mp4")
            logo_path = os.path.join(td, "logo.png")
            for path in (video_path, logo_path):
                with open(path, "wb"):
                    pass

            with mock.patch.object(cg.os.path, "exists", side_effect=self._fake_exists(real_exists)), \
                 mock.patch.object(cg.shutil, "which", return_value="/usr/bin/node"), \
                 mock.patch("subprocess.Popen", side_effect=capture):
                cg._render_with_remotion(
                    video_path=video_path,
                    words=[{"word": "hello", "start": 0.0, "end": 0.5}],
                    output_path=os.path.join(td, "captioned.mp4"),
                    logo_path=logo_path,
                    **kwargs,
                )
        return seen

    def test_the_crop_cuts_reach_the_caption_pass(self):
        payload = self._render_payload(caption_style="branded", shot_cuts=[3.5, 9.0])
        self.assertEqual(payload["shotCuts"], [3.5, 9.0])
        self.assertEqual(self._render_payload(caption_style="branded")["shotCuts"], [])

    def test_captions_off_still_draws_the_rest(self):
        """Captions off is not "draw nothing".

        The logo, the chip, the bar and the cards are drawn by the same pass
        the captions ride on. Turning the words off used to take every one of
        them with it, which is what an uploaded clip asks for by default: the
        clip came back bare and nothing said why.
        """
        argv = self._render_args(caption_style="hormozi", captions=False,
                                  topic={"label": "Fitness"})

        self.assertIn("--logo", argv, "the logo went with the captions")
        self.assertIn("--topic", argv, "the chip went with the captions")

        # The pass runs; it is handed no words to draw.
        self.assertEqual(
            self._render_words(caption_style="hormozi", captions=False), [])

    def test_a_failed_overlay_is_not_delivered_as_a_finished_clip(self):
        """Silence is the failure mode this switch exists to stop.

        Nothing but Remotion draws a chip, a bar or a card, so when it fails
        there is no degraded version to hand back. Returning the bare cut would
        report success for a clip missing everything it was asked for.
        """
        real_exists = os.path.exists

        with tempfile.TemporaryDirectory() as td:
            video_path = os.path.join(td, "video.mp4")
            with open(video_path, "wb"):
                pass

            with mock.patch.object(cg.os.path, "exists",
                                   side_effect=self._fake_exists(real_exists)), \
                 mock.patch.object(cg.shutil, "which", return_value="/usr/bin/node"), \
                 mock.patch("subprocess.Popen",
                            side_effect=lambda *a, **kw: self._fake_popen(returncode=1, stderr="boom")):
                ok, _ = cg._render_with_remotion(
                    video_path=video_path,
                    words=[],
                    caption_style="hormozi",
                    output_path=os.path.join(td, "captioned.mp4"),
                    topic={"label": "Fitness"},
                    captions=False,
                )
        self.assertFalse(ok, "a failed overlay render must not report success")

    def test_captions_on_is_unchanged(self):
        """The ordinary render must not have moved."""
        words = self._render_words(caption_style="hormozi", captions=True)
        self.assertEqual([w["word"] for w in words], ["hello"])

    def test_no_caption_style_gates_the_logo(self):
        """The gate that dropped it lived in the style config, so guard that.

        Every style carried `logo_support`, and only branded said true. A logo
        is the show's; if a per-style opt-out comes back, three quarters of
        renders silently lose their watermark again.
        """
        from config.caption_styles import STYLES

        for name, config in STYLES.items():
            self.assertNotIn(
                "logo_support", config,
                f"{name} decides whether the show's logo is drawn",
            )

    def test_name_card_reaches_the_renderer(self):
        argv = self._render_args(
            caption_style="subtle",
            name_card={"title": "Jamie Gull", "subtitle": "Wave Function Ventures"},
        )
        self.assertIn("--name-card", argv)
        self.assertIn("Jamie Gull", argv)
        self.assertIn("--name-card-sub", argv)

    def test_motion_reaches_the_renderer_as_one_value(self):
        argv = self._render_args(
            caption_style="subtle",
            motion={"captions": {"enter": "pop", "exit": "sink", "duration": 8, "feel": "soft"}},
        )
        self.assertIn("--motion", argv)
        payload = json.loads(argv[argv.index("--motion") + 1])
        self.assertEqual(payload["captions"]["enter"], "pop")

    def test_theme_reaches_the_renderer_as_one_value(self):
        argv = self._render_args(
            caption_style="subtle",
            theme={"pack": "collage", "motion": "stop-motion"},
        )
        self.assertIn("--theme", argv)
        payload = json.loads(argv[argv.index("--theme") + 1])
        self.assertEqual(payload["pack"], "collage")
        self.assertEqual(payload["motion"], "stop-motion")

    def test_no_theme_sends_no_theme_flag(self):
        argv = self._render_args(caption_style="subtle")
        self.assertNotIn("--theme", argv)

    def test_layout_values_reach_remotion_unchanged(self):
        argv = self._render_args(
            caption_style="branded", caption_position="center", caption_font_scale=125,
            logo_position="bottom-right", logo_scale=0.75,
        )
        self.assertEqual(argv[argv.index("--caption-position") + 1], "center")
        self.assertEqual(argv[argv.index("--caption-font-scale") + 1], "125")
        self.assertEqual(argv[argv.index("--logo-position") + 1], "bottom-right")
        self.assertEqual(argv[argv.index("--logo-scale") + 1], "0.75")

    def test_remotion_runtime_failure_does_not_disable_future_clips(self):
        real_exists = os.path.exists

        with tempfile.TemporaryDirectory() as td:
            video_path = os.path.join(td, "video.mp4")
            output_path = os.path.join(td, "captioned.mp4")
            with open(video_path, "wb"):
                pass

            with mock.patch.object(cg.os.path, "exists", side_effect=self._fake_exists(real_exists)), \
                 mock.patch.object(cg.shutil, "which", return_value="/usr/bin/node"), \
                 mock.patch("subprocess.Popen",
                            side_effect=lambda *a, **kw: self._fake_popen(
                                returncode=1, stdout="Error: transient render failure")) as mock_run:
                first = cg._render_with_remotion(
                    video_path=video_path,
                    words=[{"word": "hello", "start": 0.0, "end": 0.5}],
                    caption_style="branded",
                    output_path=output_path,
                )
                second = cg._render_with_remotion(
                    video_path=video_path,
                    words=[{"word": "world", "start": 0.5, "end": 1.0}],
                    caption_style="branded",
                    output_path=output_path,
                )

        self.assertEqual(first, (False, None))
        self.assertEqual(second, (False, None))
        self.assertIsNone(cg._remotion_available)
        # One render per clip: the second clip was not skipped.
        renders = [c for c in mock_run.call_args_list if "render.mjs" in " ".join(map(str, c.args[0]))]
        self.assertEqual(len(renders), 2)

    def test_remotion_timeout_does_not_disable_future_clips(self):
        real_exists = os.path.exists

        with tempfile.TemporaryDirectory() as td:
            video_path = os.path.join(td, "video.mp4")
            output_path = os.path.join(td, "captioned.mp4")
            with open(video_path, "wb"):
                pass

            with mock.patch.object(cg.os.path, "exists", side_effect=self._fake_exists(real_exists)), \
                 mock.patch.object(cg.shutil, "which", return_value="/usr/bin/node"), \
                 mock.patch.object(cg.os, "getpgid", return_value=4242, create=True), \
                 mock.patch.object(cg.os, "killpg", create=True) as mock_killpg, \
                 mock.patch("subprocess.Popen",
                            side_effect=lambda *a, **kw: self._fake_popen(timeout=600)) as mock_run:
                first = cg._render_with_remotion(
                    video_path=video_path,
                    words=[{"word": "hello", "start": 0.0, "end": 0.5}],
                    caption_style="branded",
                    output_path=output_path,
                )
                second = cg._render_with_remotion(
                    video_path=video_path,
                    words=[{"word": "world", "start": 0.5, "end": 1.0}],
                    caption_style="branded",
                    output_path=output_path,
                )

        self.assertEqual(first, (False, None))
        self.assertEqual(second, (False, None))
        self.assertIsNone(cg._remotion_available)
        # One render per clip: the second clip was not skipped.
        renders = [c for c in mock_run.call_args_list if "render.mjs" in " ".join(map(str, c.args[0]))]
        self.assertEqual(len(renders), 2)
        self.assertTrue(mock_killpg.called, "a timed-out render must signal its process group")
        self.assertEqual(mock_killpg.call_args_list[0].args, (4242, cg.signal.SIGTERM))

    def test_remotion_failure_report_takes_bytes_as_well_as_text(self):
        # TimeoutExpired carries what the child had written and does not honour
        # text mode when it does, so the reporter has to take either.
        err = io.StringIO()
        with mock.patch.object(cg.sys, "stderr", err):
            cg._report_remotion_failure("render", b"bundled in 3.1s\n", "no browser found\n")
        printed = err.getvalue()
        self.assertIn("bundled in 3.1s", printed)
        self.assertIn("no browser found", printed)

    def test_remotion_failure_report_survives_undecodable_bytes(self):
        err = io.StringIO()
        with mock.patch.object(cg.sys, "stderr", err):
            cg._report_remotion_failure("render", b"\xff\xfe broke", None)
        self.assertIn("broke", err.getvalue())

    def test_trim_weak_opening_cuts_initial_dead_air(self):
        words = [
            {"word": "We", "start": 3.2, "end": 3.4},
            {"word": "built", "start": 3.4, "end": 3.8},
        ]
        trimmed = cg._trim_weak_opening(words, start_second=0.0, end_second=12.0)
        self.assertEqual(trimmed, 3.0)

    def test_trim_weak_opening_skips_setup_words(self):
        words = [
            {"word": "So", "start": 10.0, "end": 10.2},
            {"word": "yeah", "start": 10.2, "end": 10.35},
            {"word": "we", "start": 10.5, "end": 10.62},
            {"word": "launched", "start": 10.62, "end": 10.95},
        ]
        trimmed = cg._trim_weak_opening(words, start_second=10.0, end_second=24.0)
        self.assertGreaterEqual(trimmed, 10.35)

    def test_trim_weak_opening_preserves_question_hook(self):
        words = [
            {"word": "Why?", "start": 5.0, "end": 5.2},
            {"word": "would", "start": 5.2, "end": 5.35},
            {"word": "anyone", "start": 5.35, "end": 5.6},
        ]
        trimmed = cg._trim_weak_opening(words, start_second=5.0, end_second=20.0)
        self.assertEqual(trimmed, 5.0)

    def test_select_problematic_scene_cuts_flags_tail_and_clusters(self):
        cuts = [5.0, 10.0, 10.7, 18.4]
        flagged = cg._select_problematic_scene_cuts(cuts, duration=20.0)
        self.assertIn(10.0, flagged)
        self.assertIn(10.7, flagged)
        self.assertIn(18.4, flagged)
        self.assertNotIn(5.0, flagged)

    def test_select_problematic_scene_cuts_returns_empty_when_clean(self):
        cuts = [3.0, 9.0, 15.0]
        flagged = cg._select_problematic_scene_cuts(cuts, duration=30.0)
        self.assertEqual(flagged, [])

    def test_auto_fix_transition_jumps_is_bounded_by_max_passes(self):
        with mock.patch.object(cg, "_get_media_duration", return_value=40.0), \
             mock.patch.object(cg, "_detect_scene_cuts", return_value=[10.0, 10.6, 38.8]) as detect_mock, \
             mock.patch.object(cg, "_apply_local_transition_smoothing", return_value=True) as smooth_mock, \
             mock.patch.object(cg.os, "replace") as replace_mock:
            fixed = cg._auto_fix_transition_jumps("/tmp/fake.mp4", max_passes=2)

        self.assertTrue(fixed)
        self.assertEqual(smooth_mock.call_count, 2)
        self.assertEqual(detect_mock.call_count, 2)
        self.assertEqual(replace_mock.call_count, 2)


    def test_auto_fix_transition_jumps_leaves_designed_cuts_sharp(self):
        with mock.patch.object(cg, "_get_media_duration", return_value=40.0), \
             mock.patch.object(cg, "_detect_scene_cuts", return_value=[10.0, 10.6, 38.8]), \
             mock.patch.object(cg, "_apply_local_transition_smoothing", return_value=True) as smooth_mock, \
             mock.patch.object(cg.os, "replace"):
            fixed = cg._auto_fix_transition_jumps(
                "/tmp/fake.mp4", max_passes=1, designed=[10.1, 10.5, 38.9],
            )

        self.assertFalse(fixed)
        smooth_mock.assert_not_called()

    def test_designed_cuts_come_from_card_windows(self):
        cards = [{"kind": "stat", "start": 4, "end": 9.5}, {"kind": "quote", "start": 12.0, "end": True}, "junk"]
        self.assertEqual(cg._designed_cuts(cards), [4.0, 9.5, 12.0])
        self.assertEqual(cg._designed_cuts(None), [])

    def test_designed_cuts_shift_by_the_intro(self):
        cards = [{"kind": "stat", "start": 4, "end": 9.5}]
        self.assertEqual(cg._designed_cuts(cards, offset=2.5), [6.5, 12.0])


class TransitionAutofixGatingTests(unittest.TestCase):
    def test_multi_segment_cut_can_jump(self):
        self.assertTrue(cg._reframe_can_jump(
            reframe=True, crop_strategy="face",
            keep_segments=[{"start": 0, "end": 5}, {"start": 8, "end": 12}],
        ))

    def test_non_reframe_format_cannot_jump(self):
        self.assertFalse(cg._reframe_can_jump(reframe=False, crop_strategy="face"))

    def test_center_crop_cannot_jump(self):
        self.assertFalse(cg._reframe_can_jump(reframe=True, crop_strategy="center"))

    def test_face_follow_can_jump_without_speaker_labels(self):
        # whisper.cpp (the default engine) skips diarization, so the tracker
        # still snaps between faces with every word unlabeled.
        self.assertTrue(cg._reframe_can_jump(reframe=True, crop_strategy="face"))

    def test_speaker_strategies_can_jump(self):
        self.assertTrue(cg._reframe_can_jump(reframe=True, crop_strategy="speaker"))
        self.assertTrue(cg._reframe_can_jump(reframe=True, crop_strategy="speaker-hardcut"))

    def test_manual_crop_jumps_only_with_multiple_keyframes(self):
        self.assertFalse(cg._reframe_can_jump(
            reframe=True, crop_strategy="manual", crop_keyframes=[{"t": 0, "x_pct": 50}],
        ))
        self.assertTrue(cg._reframe_can_jump(
            reframe=True, crop_strategy="manual",
            crop_keyframes=[{"t": 0, "x_pct": 20}, {"t": 3, "x_pct": 80}],
        ))

    def test_default_engine_face_crop_runs_autofix(self):
        env = {k: v for k, v in os.environ.items() if k != "PODCLI_TRANSITION_AUTOFIX_PASSES"}
        with mock.patch.dict(os.environ, env, clear=True):
            passes = cg._transition_autofix_passes(
                cg._reframe_can_jump(reframe=True, crop_strategy="face", crop_keyframes=None)
            )
        self.assertEqual(passes, 2)

    def test_default_passes_gated_by_jump_potential(self):
        env = {k: v for k, v in os.environ.items() if k != "PODCLI_TRANSITION_AUTOFIX_PASSES"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(cg._transition_autofix_passes(True), 2)
            self.assertEqual(cg._transition_autofix_passes(False), 0)

    def test_env_override_wins(self):
        with mock.patch.dict(os.environ, {"PODCLI_TRANSITION_AUTOFIX_PASSES": "1"}):
            self.assertEqual(cg._transition_autofix_passes(False), 1)
            self.assertEqual(cg._transition_autofix_passes(True), 1)
        with mock.patch.dict(os.environ, {"PODCLI_TRANSITION_AUTOFIX_PASSES": "0"}):
            self.assertEqual(cg._transition_autofix_passes(True), 0)

    def test_env_override_is_clamped_and_validated(self):
        with mock.patch.dict(os.environ, {"PODCLI_TRANSITION_AUTOFIX_PASSES": "9"}):
            self.assertEqual(cg._transition_autofix_passes(False), 2)
        with mock.patch.dict(os.environ, {"PODCLI_TRANSITION_AUTOFIX_PASSES": "junk"}):
            self.assertEqual(cg._transition_autofix_passes(True), 2)

    def test_preserve_timing_skips_transition_autofix(self):
        with mock.patch.dict(os.environ, {"PODCLI_TRANSITION_AUTOFIX_PASSES": "2"}):
            self.assertEqual(
                cg._render_transition_autofix_passes(
                    preserve_timing=True,
                    reframe=True,
                    crop_strategy="face",
                ),
                0,
            )

    def test_regular_face_crop_still_runs_transition_autofix(self):
        with mock.patch.dict(os.environ, {"PODCLI_TRANSITION_AUTOFIX_PASSES": "2"}):
            self.assertEqual(
                cg._render_transition_autofix_passes(
                    preserve_timing=False,
                    reframe=True,
                    crop_strategy="face",
                ),
                2,
            )


class OutputPathReservationTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="podcli-output-test-")
        cg._reserved_output_paths.clear()
        self.addCleanup(cg._reserved_output_paths.clear)
        self.addCleanup(shutil.rmtree, self.tmpdir, ignore_errors=True)

    def test_duplicate_title_gets_a_suffix(self):
        first = cg._reserve_output_path(self.tmpdir, "same_title_short", ".mp4")
        second = cg._reserve_output_path(self.tmpdir, "same_title_short", ".mp4")
        third = cg._reserve_output_path(self.tmpdir, "same_title_short", ".mp4")
        self.assertEqual(os.path.basename(first), "same_title_short.mp4")
        self.assertEqual(os.path.basename(second), "same_title_short-2.mp4")
        self.assertEqual(os.path.basename(third), "same_title_short-3.mp4")

    def test_concurrent_renders_of_one_title_never_share_a_file(self):
        barrier = threading.Barrier(8)

        def render(i):
            barrier.wait()
            path = cg._reserve_output_path(self.tmpdir, "duplicate_short", ".mp4")
            with open(path, "w", encoding="utf-8") as f:
                f.write(f"clip-{i}")
            return path

        with ThreadPoolExecutor(max_workers=8) as pool:
            paths = list(pool.map(render, range(8)))

        self.assertEqual(len(set(paths)), 8)
        contents = []
        for p in paths:
            self.assertTrue(os.path.exists(p))
            with open(p, encoding="utf-8") as f:
                contents.append(f.read())
        self.assertEqual(len(set(contents)), 8)

    def test_sidecar_paths_inherit_the_unique_stem(self):
        cg._reserve_output_path(self.tmpdir, "same_title_short", ".mp4")
        second = cg._reserve_output_path(self.tmpdir, "same_title_short", ".mp4")
        base, _ = os.path.splitext(second)
        self.assertTrue(base.endswith("same_title_short-2"))


class BoundRangeToSourceTests(unittest.TestCase):
    """A requested range past the end of the source must be clamped before
    it reaches ffmpeg's -ss/-t cut, which would otherwise silently stop at
    EOF and under-deliver instead of failing."""

    def test_unknown_source_duration_leaves_range_untouched(self):
        end, segs = cg._bound_range_to_source(10.0, 999.0, None, source_duration=0.0)
        self.assertEqual(end, 999.0)
        self.assertIsNone(segs)

    def test_end_second_clamped_to_source_duration(self):
        end, segs = cg._bound_range_to_source(5.0, 120.0, None, source_duration=42.0)
        self.assertEqual(end, 42.0)
        self.assertIsNone(segs)

    def test_end_second_within_source_is_unchanged(self):
        end, _ = cg._bound_range_to_source(5.0, 20.0, None, source_duration=42.0)
        self.assertEqual(end, 20.0)

    def test_start_at_or_past_source_duration_raises(self):
        with self.assertRaises(ValueError):
            cg._bound_range_to_source(42.0, 50.0, None, source_duration=42.0)
        with self.assertRaises(ValueError):
            cg._bound_range_to_source(50.0, 60.0, None, source_duration=42.0)

    def test_keep_segments_clamped_and_out_of_range_ones_dropped(self):
        segs_in = [
            {"start": 5.0, "end": 10.0},
            {"start": 35.0, "end": 60.0},  # end runs past source
            {"start": 50.0, "end": 55.0},  # starts past source entirely
        ]
        end, segs = cg._bound_range_to_source(5.0, 60.0, segs_in, source_duration=42.0)
        self.assertEqual(end, 42.0)
        self.assertEqual(segs, [
            {"start": 5.0, "end": 10.0},
            {"start": 35.0, "end": 42.0},
        ])

    def test_all_keep_segments_dropped_falls_back_to_none(self):
        segs_in = [{"start": 50.0, "end": 55.0}]
        _, segs = cg._bound_range_to_source(5.0, 60.0, segs_in, source_duration=42.0)
        self.assertIsNone(segs)


def _word(text, start, end, speaker=None):
    return {"word": text, "start": start, "end": end, "speaker": speaker}


def _two_sentences():
    return [
        _word("We", 0.05, 0.3),
        _word("went", 0.3, 0.6),
        _word("to", 0.6, 0.9),
        _word("the", 0.9, 1.2),
        _word("store.", 1.2, 1.8),
        _word("Then", 2.0, 2.3),
        _word("we", 2.3, 2.6),
        _word("left", 2.6, 3.0),
        _word("early", 3.0, 3.5),
        _word("today.", 3.5, 4.0),
    ]


def _run_on(count, speaker="A"):
    return [_word(f"w{i}", i * 0.5, i * 0.5 + 0.5, speaker) for i in range(count)]


class SnapToSentenceStartTests(unittest.TestCase):
    def test_mid_sentence_start_moves_back_to_the_sentence_start(self):
        start = cg._snap_to_sentence_start(_two_sentences(), 2.4, 20.0)
        self.assertAlmostEqual(start, 1.92, places=3)

    def test_start_right_after_a_long_pause_stays(self):
        words = [
            _word("done.", 9.0, 10.0),
            _word("So", 10.8, 11.1),
            _word("anyway", 11.1, 11.6),
            _word("then", 11.6, 12.0),
        ]
        self.assertEqual(cg._snap_to_sentence_start(words, 10.8, 20.0), 10.8)

    def test_start_in_the_gap_before_a_sentence_start_stays(self):
        self.assertEqual(cg._snap_to_sentence_start(_two_sentences(), 1.9, 20.0), 1.9)

    def test_a_word_straddling_the_start_pulls_it_to_the_word_onset(self):
        words = [_word("done.", 0.0, 1.0), _word("Hello", 3.0, 3.6), _word("there", 3.6, 4.0)]
        start = cg._snap_to_sentence_start(words, 3.3, 20.0)
        self.assertAlmostEqual(start, 2.92, places=3)

    def test_never_returns_below_zero(self):
        words = [_word("Hello", 0.05, 0.4), _word("there", 0.4, 0.8), _word("friend", 0.8, 1.2)]
        self.assertEqual(cg._snap_to_sentence_start(words, 0.5, 20.0), 0.0)

    def test_search_back_is_capped_at_six_seconds(self):
        words = _run_on(20)
        self.assertEqual(cg._snap_to_sentence_start(words, 7.1, 20.0), 7.1)

    def test_search_back_finds_a_start_inside_six_seconds(self):
        words = _run_on(20)
        words[8] = _word("w8.", 4.0, 4.5, "A")
        start = cg._snap_to_sentence_start(words, 7.1, 20.0)
        # The head pad stops at the previous word, which ends right at 4.5.
        self.assertAlmostEqual(start, 4.5, places=3)

    def test_speaker_change_stops_the_forward_search(self):
        words = _run_on(20) + [_word("Right.", 10.0, 10.5, "B")]
        self.assertEqual(cg._snap_to_sentence_start(words, 7.1, 12.0), 7.1)

    def test_forward_search_finds_a_same_speaker_start(self):
        words = _run_on(20)
        words[18] = _word("w18.", 9.0, 9.5, "A")
        start = cg._snap_to_sentence_start(words, 7.1, 20.0)
        self.assertAlmostEqual(start, 9.5, places=3)

    def test_forward_search_is_capped_at_three_seconds(self):
        words = _run_on(30)
        words[22] = _word("w22.", 11.0, 11.5, "A")
        self.assertEqual(cg._snap_to_sentence_start(words, 7.1, 20.0), 7.1)

    def test_forward_search_never_lands_inside_the_last_half_second(self):
        words = _run_on(20)
        words[18] = _word("w18.", 9.0, 9.5, "A")
        self.assertEqual(cg._snap_to_sentence_start(words, 7.1, 9.8), 7.1)

    def test_no_words_in_range_returns_start_unchanged(self):
        self.assertEqual(cg._snap_to_sentence_start(_two_sentences(), 50.0, 60.0), 50.0)


class SnapToSentenceEndTests(unittest.TestCase):
    def test_end_extends_to_the_period_with_a_tail_pad(self):
        end = cg._snap_to_sentence_end(_two_sentences(), 0.0, 2.2)
        self.assertAlmostEqual(end, 4.15, places=3)

    def test_end_already_on_a_period_gets_the_tail_pad(self):
        end = cg._snap_to_sentence_end(_two_sentences(), 0.0, 3.9)
        self.assertAlmostEqual(end, 4.15, places=3)

    def test_end_past_the_tail_pad_is_left_alone(self):
        end = cg._snap_to_sentence_end(_two_sentences(), 0.0, 4.5)
        self.assertEqual(end, 4.5)

    def test_a_pause_over_six_tenths_is_a_boundary(self):
        words = [
            _word("so", 4.0, 4.4),
            _word("then", 4.4, 5.0),
            _word("Next.", 5.9, 6.3),
        ]
        self.assertAlmostEqual(cg._snap_to_sentence_end(words, 4.0, 4.5), 5.15, places=3)

    def test_a_short_pause_is_not_a_boundary(self):
        words = [
            _word("so", 4.0, 4.4),
            _word("then", 4.4, 5.0),
            _word("next.", 5.4, 5.8),
        ]
        self.assertAlmostEqual(cg._snap_to_sentence_end(words, 4.0, 4.5), 5.95, places=3)

    def test_extension_reaches_five_seconds_past_the_end(self):
        words = _run_on(12)
        words[10] = _word("w10.", 5.0, 5.5, "A")
        end = cg._snap_to_sentence_end(words, 0.0, 0.5)
        # w11 starts where w10 ends, so no tail pad fits and w10 stays whole.
        self.assertAlmostEqual(end, 5.5, places=3)

    def test_extension_stops_beyond_five_seconds(self):
        words = _run_on(14)
        words[12] = _word("w12.", 6.0, 6.5, "A")
        self.assertEqual(cg._snap_to_sentence_end(words, 0.0, 0.5), 0.5)

    def test_speaker_change_stops_the_extension(self):
        words = [
            _word("and", 1.0, 1.3, "A"),
            _word("then", 1.3, 1.6, "A"),
            _word("ok.", 1.6, 2.0, "B"),
        ]
        self.assertEqual(cg._snap_to_sentence_end(words, 0.5, 1.4), 1.4)

    def test_no_words_in_range_returns_end_unchanged(self):
        self.assertEqual(cg._snap_to_sentence_end(_two_sentences(), 50.0, 60.0), 60.0)


class CleanClipEdgeTests(unittest.TestCase):
    """Edge cases taken from a real episode's clips."""

    def test_end_pad_stops_before_the_next_word(self):
        words = [
            _word("is", 156.47, 156.59),
            _word("extraordinary.", 156.59, 157.59),
            _word("And", 157.64, 157.76),
            _word("the", 157.76, 157.92),
        ]
        end = cg._snap_to_sentence_end(words, 150.0, 157.6)
        self.assertAlmostEqual(end, 157.62, places=3)
        self.assertLess(end, words[2]["start"])

    def test_end_pad_is_full_when_the_next_word_is_far(self):
        words = [_word("it.", 10.0, 10.5), _word("Next", 12.0, 12.3)]
        self.assertAlmostEqual(cg._snap_to_sentence_end(words, 0.0, 10.4), 10.65, places=3)

    def test_start_skips_a_laughter_tag_after_a_trailing_ellipsis(self):
        words = [
            _word("No,", 221.60, 221.65),
            _word("the...", 221.65, 221.70),
            _word("[Laughter]", 221.70, 224.60),
            _word("I", 224.60, 224.67),
            _word("had", 224.68, 224.90),
            _word("a", 224.90, 224.97),
            _word("great", 224.97, 225.33),
        ]
        start = cg._snap_to_sentence_start(words, 224.6, 252.0)
        self.assertEqual(start, 224.6)

    def test_trailing_ellipsis_does_not_end_a_sentence(self):
        words = [
            _word("Well,", 10.0, 10.3),
            _word("so...", 10.3, 10.6),
            _word("we", 10.6, 10.8),
            _word("went", 10.8, 11.1),
        ]
        self.assertAlmostEqual(cg._snap_to_sentence_start(words, 10.7, 20.0), 9.92, places=3)

    def test_start_inside_a_tag_moves_to_the_first_spoken_word(self):
        words = [
            _word("minute.", 249.03, 249.60),
            _word("[Laughter]", 249.64, 257.60),
            _word("When", 257.70, 257.90),
            _word("my", 257.90, 258.05),
        ]
        self.assertAlmostEqual(cg._snap_to_sentence_start(words, 252.0, 270.0), 257.62, places=3)

    def test_leading_silence_over_the_limit_is_cut(self):
        words = [_word("done.", 1.0, 2.0), _word("Hello", 3.0, 3.4), _word("there", 3.4, 3.8)]
        self.assertAlmostEqual(cg._snap_to_sentence_start(words, 2.3, 10.0), 2.92, places=3)

    def test_a_stretched_false_start_is_not_an_opening(self):
        # Whisper stretched "When..." over 4 s of laughter before the restart.
        words = [
            _word("minute.", 248.96, 249.62),
            _word("When...", 257.86, 261.58),
            _word("When", 261.58, 261.84),
            _word("my", 261.84, 262.00),
            _word("son", 262.14, 262.38),
        ]
        self.assertAlmostEqual(cg._snap_to_sentence_start(words, 261.6, 280.0), 261.58, places=3)

    def test_start_in_the_tail_of_a_sentence_opens_on_the_next_one(self):
        words = [
            _word("a", 184.10, 184.18),
            _word("talent.", 184.34, 184.72),
            _word("And", 185.44, 185.60),
            _word("my", 185.60, 185.73),
        ]
        self.assertAlmostEqual(cg._snap_to_sentence_start(words, 184.6, 214.0), 185.36, places=3)

    def test_start_clears_the_tail_of_the_previous_word(self):
        words = [
            _word("done.", 9.0, 10.3),
            _word("So", 10.4, 10.6),
            _word("then", 10.6, 11.0),
        ]
        self.assertAlmostEqual(cg._snap_to_sentence_start(words, 10.1, 20.0), 10.32, places=3)

    def test_end_inside_the_next_word_is_pulled_back_to_the_last_word(self):
        words = [
            _word("extraordinary.", 156.59, 157.59),
            _word("And", 157.55, 157.76),
            _word("the", 157.76, 157.92),
        ]
        self.assertAlmostEqual(cg._snap_to_sentence_end(words, 150.0, 157.6), 157.59, places=3)

    def test_end_never_cuts_into_the_last_word(self):
        words = [_word("done.", 5.0, 5.5), _word("Next", 5.5, 5.9)]
        self.assertAlmostEqual(cg._snap_to_sentence_end(words, 0.0, 5.4), 5.5, places=3)

    def test_end_ignores_a_trailing_tag(self):
        words = [
            _word("a", 248.98, 249.03),
            _word('minute."', 249.03, 249.60),
            _word("[Laughter]", 249.64, 257.60),
            _word("When...", 257.60, 261.60),
        ]
        self.assertEqual(cg._snap_to_sentence_end(words, 224.6, 252.0), 252.0)


class TailPhraseTests(unittest.TestCase):
    def _dinner_party(self):
        return [
            _word("deep", 119.58, 119.75),
            _word("with", 119.78, 119.86),
            _word("people.", 120.12, 120.44),
            _word("Am", 120.44, 120.52),
            _word("I", 120.52, 120.61),
            _word("right?", 120.76, 121.50),
            _word("Like", 121.56, 121.76),
            _word("religion", 122.00, 122.48),
            _word("and", 122.48, 122.75),
            _word("money", 122.84, 123.10),
            _word("and", 124.18, 124.32),
            _word("other", 124.32, 124.54),
            _word("things.", 124.54, 125.38),
        ]

    def test_short_question_is_taken_with_its_answer(self):
        end = cg._snap_to_sentence_end(self._dinner_party(), 100.0, 120.4, max_end=140.0)
        self.assertAlmostEqual(end, 123.25, places=3)

    def test_without_room_the_end_stays_on_the_finished_sentence(self):
        end = cg._snap_to_sentence_end(self._dinner_party(), 100.0, 120.4, max_end=122.0)
        self.assertAlmostEqual(end, 120.44, places=3)

    def test_without_max_end_there_is_no_tail(self):
        end = cg._snap_to_sentence_end(self._dinner_party(), 100.0, 120.4)
        self.assertAlmostEqual(end, 120.44, places=3)

    def test_a_long_answer_to_the_question_is_left_out(self):
        words = self._dinner_party()[:6] + [
            _word(f"w{i}", 121.56 + i * 0.3, 121.86 + i * 0.3) for i in range(20)
        ] + [_word("done.", 127.56, 128.0)]
        end = cg._snap_to_sentence_end(words, 100.0, 120.4, max_end=200.0)
        self.assertAlmostEqual(end, 120.44, places=3)

    def test_a_long_next_sentence_is_left_out(self):
        words = [
            _word("extraordinary.", 156.80, 157.62),
            _word("And", 157.62, 157.72),
        ] + [_word(f"w{i}", 157.72 + i * 0.3, 158.02 + i * 0.3) for i in range(12)]
        end = cg._snap_to_sentence_end(words, 150.0, 157.6, max_end=200.0)
        self.assertAlmostEqual(end, 157.62, places=3)

    def test_short_closing_statement_is_taken(self):
        words = [
            _word("works.", 10.0, 10.5),
            _word("Every", 10.55, 10.8),
            _word("time.", 10.8, 11.2),
            _word("Next", 12.5, 12.8),
        ]
        end = cg._snap_to_sentence_end(words, 0.0, 10.4, max_end=30.0)
        self.assertAlmostEqual(end, 11.35, places=3)

    def test_a_pause_before_the_phrase_ends_the_clip(self):
        words = [
            _word("works.", 10.0, 10.5),
            _word("Every", 10.9, 11.1),
            _word("time.", 11.1, 11.4),
        ]
        end = cg._snap_to_sentence_end(words, 0.0, 10.4, max_end=30.0)
        self.assertAlmostEqual(end, 10.65, places=3)


class SentenceEndLimitTests(unittest.TestCase):
    def _run_up_to(self, count, last_word):
        words = [_word(f"w{i}", 55.0 + i * 0.5, 55.5 + i * 0.5, "A") for i in range(count)]
        return words + [last_word]

    def test_a_completion_past_max_end_keeps_the_requested_end(self):
        words = self._run_up_to(11, _word("end.", 60.5, 61.0, "A"))
        self.assertEqual(cg._snap_to_sentence_end(words, 30.0, 59.0, max_end=60.0), 59.0)

    def test_the_tail_pad_of_a_completion_stops_at_max_end(self):
        words = self._run_up_to(9, _word("end.", 59.5, 59.95, "A"))
        self.assertAlmostEqual(cg._snap_to_sentence_end(words, 30.0, 59.0, max_end=60.0), 60.0, places=3)

    def test_a_pause_boundary_past_max_end_keeps_the_requested_end(self):
        words = [_word("so", 58.5, 59.0, "A"), _word("then", 59.0, 60.4, "A"), _word("Next", 61.2, 61.5, "A")]
        self.assertEqual(cg._snap_to_sentence_end(words, 30.0, 59.0, max_end=60.0), 59.0)

    def test_the_pad_after_a_finished_sentence_stops_at_max_end(self):
        words = [_word("works.", 59.5, 59.95, "A"), _word("Next", 62.0, 62.3, "B")]
        self.assertAlmostEqual(cg._snap_to_sentence_end(words, 30.0, 59.9, max_end=60.0), 60.0, places=3)


class SentenceSnapRangeTests(unittest.TestCase):
    def test_a_snapped_end_past_the_source_is_clamped(self):
        words = _two_sentences()
        end = cg._snap_to_sentence_end(words, 0.0, 2.2)
        bounded, _ = cg._bound_range_to_source(0.0, end, None, source_duration=4.05)
        self.assertAlmostEqual(end, 4.15, places=3)
        self.assertEqual(bounded, 4.05)


class TighteningRevertTests(unittest.TestCase):
    """Laughter is no longer a word, so tightening can cut most of a clip.
    The revert must keep the snapped edges, not the raw requested range."""

    class _Stop(Exception):
        pass

    def _cut_range(self, words, keep_segments):
        cut = mock.Mock(side_effect=self._Stop())
        with tempfile.TemporaryDirectory() as td:
            video = os.path.join(td, "ep.mp4")
            with open(video, "wb") as fh:
                fh.write(b"x")
            with mock.patch.object(cg, "_get_media_duration", return_value=100.0), \
                 mock.patch.object(cg, "probe_has_audio_stream", return_value=True), \
                 mock.patch("services.audiogram.is_audio_only", return_value=False), \
                 mock.patch.object(cg, "cut_segment", cut):
                with self.assertRaises(self._Stop):
                    cg.generate_clip(
                        video_path=video, start_second=keep_segments[0]["start"],
                        end_second=keep_segments[-1]["end"], transcript_words=words,
                        keep_segments=keep_segments, output_dir=td,
                    )
        return cut.call_args.args[2], cut.call_args.args[3]

    def test_long_laughter_keeps_the_clean_edges(self):
        words = [
            _word("done.", 0.0, 1.0),
            _word("So", 1.5, 1.8), _word("this", 1.8, 2.2), _word("works.", 2.2, 3.0),
            _word("And", 12.0, 12.3), _word("more", 12.3, 12.8), _word("here.", 12.8, 13.5),
        ] + [_word(f"w{i}", 13.5 + i * 0.5, 14.0 + i * 0.5) for i in range(11)] + [_word("end.", 19.0, 19.6)]
        start, end = self._cut_range(words, [{"start": 0.9, "end": 20.0}])
        self.assertAlmostEqual(start, 1.42, places=3)
        self.assertAlmostEqual(end, 20.0, places=3)


class SentenceSnapOrderTests(unittest.TestCase):
    class _Stop(Exception):
        pass

    def _generate(self, **kwargs):
        calls = []

        def recording(name, fn):
            def wrapper(*args, **kw):
                calls.append(name)
                return fn(*args, **kw)
            return wrapper

        cut = mock.Mock(side_effect=self._Stop())
        with tempfile.TemporaryDirectory() as td:
            video = os.path.join(td, "ep.mp4")
            with open(video, "wb") as fh:
                fh.write(b"x")
            with mock.patch.object(cg, "_get_media_duration", return_value=4.05), \
                 mock.patch.object(cg, "probe_has_audio_stream", return_value=True), \
                 mock.patch("services.audiogram.is_audio_only", return_value=False), \
                 mock.patch.object(cg, "cut_segment", cut), \
                 mock.patch.object(cg, "_snap_to_sentence_start", recording("start", cg._snap_to_sentence_start)), \
                 mock.patch.object(cg, "_trim_weak_opening", recording("trim", cg._trim_weak_opening)), \
                 mock.patch.object(cg, "_snap_to_sentence_end", recording("end", cg._snap_to_sentence_end)):
                with self.assertRaises(self._Stop):
                    cg.generate_clip(
                        video_path=video,
                        transcript_words=_two_sentences(),
                        clean_fillers=False,
                        output_dir=td,
                        **kwargs,
                    )
        return calls, cut

    def test_single_range_snaps_start_then_trims_then_snaps_end(self):
        calls, cut = self._generate(start_second=2.4, end_second=3.2, trim_opening=True)

        self.assertEqual(calls, ["start", "trim", "end"])
        args = cut.call_args.args
        self.assertAlmostEqual(args[2], 1.92, places=3)
        self.assertEqual(args[3], 4.05)

    def test_explicit_trim_opening_false_keeps_the_requested_start(self):
        calls, cut = self._generate(start_second=2.4, end_second=3.2, trim_opening=False)

        self.assertEqual(calls, ["end"])
        self.assertEqual(cut.call_args.args[2], 2.4)

    def test_keep_segments_snap_start_then_trim_then_snap_end(self):
        calls, cut = self._generate(
            start_second=2.4,
            end_second=3.2,
            keep_segments=[{"start": 2.4, "end": 3.2}],
            trim_opening=True,
        )

        self.assertEqual(calls, ["start", "trim", "end"])
        args = cut.call_args.args
        self.assertAlmostEqual(args[2], 1.92, places=3)
        self.assertEqual(args[3], 4.05)


@unittest.skipUnless(
    shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe not installed"
)
class SidecarsAndCleanVariantTests(unittest.TestCase):
    """Real render, forced onto the ASS path (center crop, no Remotion/node
    dependency) so it stays fast and deterministic. Covers the sidecar and
    clean-variant wiring added to generate_clip, which nothing else here
    exercises end to end."""

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="podcli-sidecar-test-")
        cls.src = os.path.join(cls.tmpdir, "src.mp4")
        subprocess.run(
            [
                "ffmpeg", "-y", "-loglevel", "error",
                "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25:duration=3",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                cls.src,
            ],
            check=True, capture_output=True,
        )

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def test_writes_sidecars_and_clean_variant(self):
        from services import clip_generator as cg

        words = [
            {"word": "hello", "start": 0.2, "end": 0.6, "speaker": None},
            {"word": "world", "start": 0.7, "end": 1.1, "speaker": None},
            {"word": "testing", "start": 1.3, "end": 1.8, "speaker": None},
        ]
        out_dir = os.path.join(self.tmpdir, "out")
        result = cg.generate_clip(
            video_path=self.src,
            start_second=0,
            end_second=2.5,
            caption_style="subtle",
            crop_strategy="center",
            transcript_words=words,
            title="sidecar_test",
            output_dir=out_dir,
            # Burned captions aren't the point of this test (that's covered
            # by caption_renderer's own tests), turning them off here keeps
            # this test to the render pipeline's font/compositor dependencies
            # out of the way of the sidecar/clean-variant wiring under test.
            # Sidecars otherwise follow `captions`, so request them
            # explicitly for this clean (caption-free) export.
            captions=False,
            write_subtitles=True,
            clean_fillers=False,
            write_clean_variant=True,
        )

        self.assertTrue(os.path.exists(result["output_path"]))
        self.assertEqual(result["crop_strategy"], "center")
        self.assertEqual(result["crop_strategy_used"], "center")

        self.assertIn("srt_path", result)
        self.assertTrue(os.path.exists(result["srt_path"]))
        with open(result["srt_path"], encoding="utf-8") as f:
            srt_text = f.read()
        self.assertIn("hello world testing", srt_text)

        self.assertIn("vtt_path", result)
        self.assertTrue(os.path.exists(result["vtt_path"]))
        self.assertTrue(open(result["vtt_path"], encoding="utf-8").read().startswith("WEBVTT"))

        self.assertIn("clean_output_path", result)
        clean_path = result["clean_output_path"]
        self.assertTrue(os.path.exists(clean_path))
        self.assertNotEqual(clean_path, result["output_path"])

        # Clean variant: same audio presence/rough duration, no caption burn.
        self.assertTrue(cg.probe_has_audio_stream(clean_path))
        main_duration = cg._get_media_duration(result["output_path"])
        clean_duration = cg._get_media_duration(clean_path)
        self.assertAlmostEqual(main_duration, clean_duration, delta=0.5)

    def test_a_clip_with_no_caption_pass_still_gets_one_delivery_encode(self):
        """The reframe is a near-lossless intermediate. With nothing drawn over
        it, nothing re-encodes it, so it must not ship as it is."""
        from services import clip_generator as cg

        out_dir = os.path.join(self.tmpdir, "out_delivery")
        with mock.patch.object(cg, "_encode_for_delivery", wraps=cg._encode_for_delivery) as deliver:
            result = cg.generate_clip(
                video_path=self.src,
                start_second=0,
                end_second=2.0,
                caption_style="subtle",
                crop_strategy="center",
                title="delivery_test",
                output_dir=out_dir,
                captions=False,
                clean_fillers=False,
                write_clean_variant=True,
            )
        self.assertTrue(os.path.exists(result["output_path"]))
        # Once, shared by the main file and the clean variant.
        self.assertEqual(deliver.call_count, 1)
        self.assertTrue(deliver.call_args.args[0].endswith("cropped.mp4"))

    def test_the_resolve_overlay_source_ships_at_delivery_quality(self):
        """_source.mp4 sits under the overlay in Resolve: it is delivered, so
        it must not be the near-lossless intermediate (35.8 Mbps, Baseline)."""
        from services import clip_generator as cg

        def fake_remotion(video_path, output_path, **_kw):
            shutil.copy2(video_path, output_path)
            overlay = cg._kept_caption_overlay_path(output_path)
            with open(overlay, "wb") as fh:
                fh.write(b"overlay")
            return True, overlay

        words = [
            {"word": "hello", "start": 0.2, "end": 0.6, "speaker": None},
            {"word": "world", "start": 0.7, "end": 1.1, "speaker": None},
        ]
        with mock.patch.object(cg, "_render_with_remotion", side_effect=fake_remotion):
            result = cg.generate_clip(
                video_path=self.src,
                start_second=0,
                end_second=2.0,
                caption_style="hormozi",
                crop_strategy="center",
                transcript_words=words,
                title="overlay_source_test",
                output_dir=os.path.join(self.tmpdir, "out_overlay"),
                clean_fillers=False,
                keep_caption_overlay=True,
            )
        source = result["cropped_source_path"]
        self.assertTrue(source.endswith("_source.mp4"))
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=profile", "-of", "csv=p=0", source],
            capture_output=True, text=True, check=True,
        )
        self.assertEqual(probe.stdout.strip(), "High")

    def test_non_speech_tags_never_reach_the_subtitles(self):
        from services import clip_generator as cg

        words = [
            {"word": "hello", "start": 0.2, "end": 0.6, "speaker": None},
            {"word": "[", "start": 0.6, "end": 0.7, "speaker": None},
            {"word": "Laughter", "start": 0.7, "end": 1.2, "speaker": None},
            {"word": "]", "start": 1.2, "end": 1.3, "speaker": None},
            {"word": "(applause)", "start": 1.3, "end": 1.5, "speaker": None},
            {"word": "world.", "start": 1.5, "end": 1.9, "speaker": None},
        ]
        result = cg.generate_clip(
            video_path=self.src,
            start_second=0,
            end_second=2.5,
            caption_style="subtle",
            crop_strategy="center",
            transcript_words=words,
            title="tag_test",
            output_dir=os.path.join(self.tmpdir, "out_tags"),
            captions=False,
            write_subtitles=True,
            clean_fillers=False,
        )
        with open(result["srt_path"], encoding="utf-8") as f:
            srt_text = f.read()
        self.assertIn("hello world.", srt_text)
        for tag in ("[", "]", "Laughter", "applause"):
            self.assertNotIn(tag, srt_text)

    def test_a_tag_split_across_the_clip_start_never_reaches_the_subtitles(self):
        from services import clip_generator as cg

        words = [
            {"word": "[", "start": 0.6, "end": 0.7, "speaker": None},
            {"word": "Laughter", "start": 0.7, "end": 1.2, "speaker": None},
            {"word": "]", "start": 1.2, "end": 1.3, "speaker": None},
            {"word": "hello", "start": 1.3, "end": 1.7, "speaker": None},
            {"word": "world.", "start": 1.7, "end": 2.1, "speaker": None},
        ]
        result = cg.generate_clip(
            video_path=self.src,
            start_second=0.8,
            end_second=2.5,
            caption_style="subtle",
            crop_strategy="center",
            transcript_words=words,
            title="split_tag_test",
            output_dir=os.path.join(self.tmpdir, "out_split_tag"),
            captions=False,
            write_subtitles=True,
            clean_fillers=False,
            trim_opening=False,
        )
        with open(result["srt_path"], encoding="utf-8") as f:
            srt_text = f.read()
        self.assertIn("hello world.", srt_text)
        for tag in ("]", "Laughter"):
            self.assertNotIn(tag, srt_text)

    def test_duration_is_content_length_not_the_file_with_intro_included(self):
        from services import clip_generator as cg

        intro_path = os.path.join(self.tmpdir, "intro.mp4")
        subprocess.run(
            [
                "ffmpeg", "-y", "-loglevel", "error",
                "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25:duration=1",
                "-f", "lavfi", "-i", "sine=frequency=330:duration=1",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                intro_path,
            ],
            check=True, capture_output=True,
        )

        out_dir = os.path.join(self.tmpdir, "out_with_intro")
        result = cg.generate_clip(
            video_path=self.src,
            start_second=0,
            end_second=2.5,
            caption_style="subtle",
            crop_strategy="center",
            title="intro_duration_test",
            output_dir=out_dir,
            captions=False,
            clean_fillers=False,
            intro_path=intro_path,
        )
        # "duration" is what clip_history and its learnings have always
        # recorded: the content's own length, not however long the delivered
        # file plays once an intro is prepended.
        self.assertAlmostEqual(result["duration"], 2.5, delta=0.3)
        self.assertIn("output_duration", result)
        self.assertAlmostEqual(result["output_duration"], 3.5, delta=0.3)
        self.assertGreater(result["output_duration"], result["duration"])

    def test_non_reframing_format_reports_fit(self):
        from services import clip_generator as cg

        result = cg.generate_clip(
            video_path=self.src,
            start_second=0,
            end_second=2.0,
            caption_style="subtle",
            crop_strategy="face",
            format="horizontal",
            title="fit_test",
            output_dir=os.path.join(self.tmpdir, "out_fit"),
            captions=False,
            clean_fillers=False,
        )
        self.assertEqual(result["crop_strategy"], "face")
        self.assertEqual(result["crop_strategy_used"], "fit")

    def test_video_only_source_does_not_require_an_audio_stream(self):
        from services import clip_generator as cg

        silent_src = os.path.join(self.tmpdir, "silent_src.mp4")
        subprocess.run(
            [
                "ffmpeg", "-y", "-loglevel", "error",
                "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25:duration=3",
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
                silent_src,
            ],
            check=True, capture_output=True,
        )
        self.assertFalse(cg.probe_has_audio_stream(silent_src))

        out_dir = os.path.join(self.tmpdir, "out_silent")
        result = cg.generate_clip(
            video_path=silent_src,
            start_second=0,
            end_second=2.5,
            caption_style="subtle",
            crop_strategy="center",
            title="silent_source_test",
            output_dir=out_dir,
            captions=False,
            clean_fillers=False,
        )
        self.assertTrue(os.path.exists(result["output_path"]))

    def test_no_sidecars_when_captions_off_and_not_explicitly_requested(self):
        from services import clip_generator as cg

        words = [{"word": "hello", "start": 0.2, "end": 0.6, "speaker": None}]
        out_dir = os.path.join(self.tmpdir, "out_no_sidecars")
        result = cg.generate_clip(
            video_path=self.src,
            start_second=0,
            end_second=2.5,
            caption_style="subtle",
            crop_strategy="center",
            transcript_words=words,
            title="no_sidecar_test",
            output_dir=out_dir,
            captions=False,
            clean_fillers=False,
        )
        self.assertTrue(os.path.exists(result["output_path"]))
        self.assertNotIn("srt_path", result)
        self.assertNotIn("vtt_path", result)
        output_base, _ = os.path.splitext(result["output_path"])
        self.assertFalse(os.path.exists(f"{output_base}.srt"))
        self.assertFalse(os.path.exists(f"{output_base}.vtt"))

    def test_rerender_clears_stale_sidecars_and_clean_variant(self):
        from services import clip_generator as cg

        words = [
            {"word": "hello", "start": 0.2, "end": 0.6, "speaker": None},
            {"word": "world", "start": 0.7, "end": 1.1, "speaker": None},
        ]
        out_dir = os.path.join(self.tmpdir, "out_rerender")
        first = cg.generate_clip(
            video_path=self.src,
            start_second=0,
            end_second=2.5,
            caption_style="subtle",
            crop_strategy="center",
            transcript_words=words,
            title="rerender_test",
            output_dir=out_dir,
            captions=False,
            write_subtitles=True,
            clean_fillers=False,
            write_clean_variant=True,
        )
        output_base, _ = os.path.splitext(first["output_path"])
        srt_path = f"{output_base}.srt"
        vtt_path = f"{output_base}.vtt"
        clean_path = f"{output_base}_clean.mp4"
        self.assertTrue(os.path.exists(srt_path))
        self.assertTrue(os.path.exists(vtt_path))
        self.assertTrue(os.path.exists(clean_path))

        # Re-render the same clip (same title/output_dir, so the same
        # output path) without subtitles or a clean variant this time.
        # Without cleanup, the previous render's .srt/.vtt/_clean.mp4
        # would sit next to the new clip describing stale content.
        cg._reserved_output_paths.discard(first["output_path"])
        second = cg.generate_clip(
            video_path=self.src,
            start_second=0,
            end_second=2.5,
            caption_style="subtle",
            crop_strategy="center",
            transcript_words=words,
            title="rerender_test",
            output_dir=out_dir,
            captions=False,
            clean_fillers=False,
            write_clean_variant=False,
        )
        self.assertEqual(second["output_path"], first["output_path"])
        self.assertFalse(os.path.exists(srt_path))
        self.assertFalse(os.path.exists(vtt_path))
        self.assertFalse(os.path.exists(clean_path))


if __name__ == "__main__":
    unittest.main()

import os
import sys
import tempfile
import unittest
from unittest import mock


ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BACKEND_ROOT = os.path.join(ROOT, "backend")
if BACKEND_ROOT not in sys.path:
    sys.path.insert(0, BACKEND_ROOT)

from services import video_processor as vp


class VideoProcessorTests(unittest.TestCase):
    def test_parse_duration_seconds_rejects_nan(self):
        self.assertIsNone(vp._parse_duration_seconds("nan"))
        self.assertIsNone(vp._parse_duration_seconds(float("inf")))
        self.assertIsNone(vp._parse_duration_seconds(0))
        self.assertEqual(vp._parse_duration_seconds("12.5"), 12.5)

    def test_get_media_duration_seconds_falls_back_to_default_on_invalid_values(self):
        fake_info = {
            "format": {"duration": "nan"},
            "streams": [{"codec_type": "video", "duration": "N/A"}],
        }
        with mock.patch.object(vp, "get_video_info", return_value=fake_info):
            duration = vp._get_media_duration_seconds("/tmp/fake.mp4", default=30.0)
        self.assertEqual(duration, 30.0)

    def test_concat_outro_uses_soft_audio_fallback_before_hard_concat(self):
        # xfade attempt returns non-zero so concat_outro falls through to
        # the hardcut_soft_audio path. Patch proc_run directly: the old
        # subprocess.run mock was a no-op since the code path migrated to
        # utils.proc.run.
        run_fail = mock.Mock(returncode=1, stdout="", stderr="xfade unavailable")
        with mock.patch.object(vp, "get_dimensions", return_value=(1080, 1920)), \
             mock.patch.object(vp, "_get_media_duration_seconds", side_effect=[20.0, 5.0]), \
             mock.patch.object(vp, "_has_audio_stream", return_value=True), \
             mock.patch.object(vp, "get_video_encode_flags", return_value=vp.CPU_FLAGS), \
             mock.patch.object(vp.os.path, "exists", return_value=False), \
             mock.patch.object(vp, "_run_ffmpeg_with_fallback") as run_ffmpeg, \
             mock.patch.object(vp, "proc_run", return_value=run_fail):
            run_ffmpeg.side_effect = [
                "/tmp/outro_scaled.mp4",  # outro scaling
                "/tmp/out.mp4",           # soft-audio fallback
            ]
            out = vp.concat_outro("/tmp/in.mp4", "/tmp/outro.mp4", "/tmp/out.mp4")

        self.assertEqual(out, "/tmp/out.mp4")
        self.assertGreaterEqual(run_ffmpeg.call_count, 2)
        self.assertEqual(run_ffmpeg.call_args_list[1].kwargs.get("label"), "outro_hardcut_soft_audio")

    def test_concat_outro_reports_the_overlap_it_rendered(self):
        def join(returncode):
            report = {}
            with mock.patch.object(vp, "get_dimensions", return_value=(1080, 1920)), \
                 mock.patch.object(vp, "_get_media_duration_seconds", side_effect=[20.0, 5.0]), \
                 mock.patch.object(vp, "_has_audio_stream", return_value=True), \
                 mock.patch.object(vp, "get_video_encode_flags", return_value=vp.CPU_FLAGS), \
                 mock.patch.object(vp.os.path, "exists", return_value=False), \
                 mock.patch.object(vp, "_run_ffmpeg_with_fallback", side_effect=["/tmp/scaled.mp4", "/tmp/out.mp4"]), \
                 mock.patch.object(vp, "proc_run", return_value=mock.Mock(returncode=returncode, stderr="")):
                vp.concat_outro("/tmp/in.mp4", "/tmp/outro.mp4", "/tmp/out.mp4",
                                crossfade_duration=0.5, report=report)
            return report

        self.assertEqual(join(0), {"overlap": 0.5})
        # Both crossfades fail, so the join falls back to a hard cut.
        self.assertEqual(join(1), {"overlap": 0.0})

    def test_soft_audio_fallback_removes_the_scaled_outro(self):
        out_dir = tempfile.mkdtemp()
        out = os.path.join(out_dir, "clip.mp4")
        scaled = out + ".outro_scaled.mp4"
        run_fail = mock.Mock(returncode=1, stdout="", stderr="xfade unavailable")

        def fake_ffmpeg(**kwargs):
            with open(kwargs["output_path"], "wb") as f:
                f.write(b"x")
            return kwargs["output_path"]

        with mock.patch.object(vp, "get_dimensions", return_value=(1080, 1920)), \
             mock.patch.object(vp, "_get_media_duration_seconds", side_effect=[20.0, 5.0]), \
             mock.patch.object(vp, "_has_audio_stream", return_value=True), \
             mock.patch.object(vp, "get_video_encode_flags", return_value=vp.CPU_FLAGS), \
             mock.patch.object(vp, "_run_ffmpeg_with_fallback", side_effect=fake_ffmpeg), \
             mock.patch.object(vp, "proc_run", return_value=run_fail):
            self.assertEqual(vp.concat_outro("/tmp/in.mp4", "/tmp/outro.mp4", out), out)

        self.assertTrue(os.path.exists(out))
        self.assertFalse(os.path.exists(scaled))

    def test_a_failed_outro_cleanup_keeps_the_finished_join(self):
        run_fail = mock.Mock(returncode=1, stdout="", stderr="xfade unavailable")
        with mock.patch.object(vp, "get_dimensions", return_value=(1080, 1920)), \
             mock.patch.object(vp, "_get_media_duration_seconds", side_effect=[20.0, 5.0]), \
             mock.patch.object(vp, "_has_audio_stream", return_value=True), \
             mock.patch.object(vp, "get_video_encode_flags", return_value=vp.CPU_FLAGS), \
             mock.patch.object(vp.os, "remove", side_effect=PermissionError("locked")), \
             mock.patch.object(vp, "_run_ffmpeg_with_fallback", side_effect=["/tmp/scaled.mp4", "/tmp/out.mp4"]) as run_ffmpeg, \
             mock.patch.object(vp, "proc_run", return_value=run_fail):
            out = vp.concat_outro("/tmp/in.mp4", "/tmp/outro.mp4", "/tmp/out.mp4")

        self.assertEqual(out, "/tmp/out.mp4")
        self.assertEqual(run_ffmpeg.call_count, 2)

    def test_resolve_speaker_sides_does_not_guess_from_transcript_order(self):
        speaker_side = vp._resolve_speaker_sides(
            segments=[(0.0, 2.0, "SPEAKER_00"), (2.0, 4.0, "SPEAKER_01")],
            detections=[
                (0.0, [{"cx": 420, "fw": 180}, {"cx": 1500, "fw": 180}]),
                (0.4, [{"cx": 430, "fw": 180}, {"cx": 1490, "fw": 180}]),
                (0.8, [{"cx": 440, "fw": 180}, {"cx": 1480, "fw": 180}]),
            ],
            width=1920,
            face_map=None,
        )

        self.assertEqual(speaker_side, {})

    def test_assign_face_tracks_keeps_ids_stable_across_frames(self):
        tracked = vp._assign_face_tracks(
            detections=[
                (0.0, [{"cx": 320, "fw": 180}, {"cx": 1420, "fw": 200}]),
                (0.1, [{"cx": 338, "fw": 176}, {"cx": 1402, "fw": 198}]),
                (0.2, [{"cx": 356, "fw": 172}, {"cx": 1388, "fw": 194}]),
            ],
            width=1920,
        )

        left_ids = [faces[0]["track_id"] for _, faces in tracked]
        right_ids = [faces[1]["track_id"] for _, faces in tracked]

        self.assertEqual(left_ids, [left_ids[0], left_ids[0], left_ids[0]])
        self.assertEqual(right_ids, [right_ids[0], right_ids[0], right_ids[0]])
        self.assertNotEqual(left_ids[0], right_ids[0])

    def test_assign_face_tracks_matches_center_solo_to_similar_size_split_face(self):
        tracked = vp._assign_face_tracks(
            detections=[
                (0.0, [{"cx": 1054, "cy": 643, "fw": 370}]),
                (0.8, [{"cx": 553, "cy": 655, "fw": 376}, {"cx": 1551, "cy": 458, "fw": 266}]),
            ],
            width=1920,
        )

        solo_id = tracked[0][1][0]["track_id"]
        split_left_id = tracked[1][1][0]["track_id"]
        split_right_id = tracked[1][1][1]["track_id"]

        self.assertEqual(solo_id, split_left_id)
        self.assertNotEqual(solo_id, split_right_id)

    def test_choose_segment_tracks_prefers_speaker_anchor_over_reaction_track(self):
        tracked_detections = [
            (0.0, [{"cx": 320, "fw": 200, "track_id": 0}]),
            (0.4, [{"cx": 330, "fw": 205, "track_id": 0}]),
            (0.8, [{"cx": 340, "fw": 198, "track_id": 0}]),
            (1.2, [{"cx": 320, "fw": 200, "track_id": 0}, {"cx": 1480, "fw": 240, "track_id": 1}]),
            (1.6, [{"cx": 1490, "fw": 238, "track_id": 1}]),
            (2.0, [{"cx": 1475, "fw": 235, "track_id": 1}]),
        ]

        segment_tracks, anchors, sides = vp._choose_segment_tracks(
            segments=[(0.0, 2.5, "SPEAKER_03")],
            tracked_detections=tracked_detections,
            speaker_side={"SPEAKER_03": "right"},
            speaker_anchor_x={"SPEAKER_03": 1500},
            width=1920,
        )

        self.assertEqual(segment_tracks[0][3], 1)
        self.assertGreater(anchors["SPEAKER_03"], 1200)
        self.assertEqual(sides["SPEAKER_03"], "right")

    def test_choose_segment_tracks_overrides_wrong_global_side_hint_with_local_evidence(self):
        tracked_detections = [
            (0.0, [{"cx": 1040, "fw": 370, "track_id": 0}]),
            (0.5, [{"cx": 1025, "fw": 365, "track_id": 0}]),
            (1.0, [{"cx": 553, "fw": 376, "track_id": 0}, {"cx": 1551, "fw": 266, "track_id": 1}]),
            (1.5, [{"cx": 560, "fw": 382, "track_id": 0}, {"cx": 1596, "fw": 297, "track_id": 1}]),
        ]

        segment_tracks, anchors, sides = vp._choose_segment_tracks(
            segments=[(0.0, 2.0, "SPEAKER_03")],
            tracked_detections=tracked_detections,
            speaker_side={"SPEAKER_03": "right"},
            speaker_anchor_x={"SPEAKER_03": 1518},
            width=1920,
        )

        self.assertEqual(segment_tracks[0][3], 0)
        self.assertLess(anchors["SPEAKER_03"], 1200)
        self.assertEqual(sides["SPEAKER_03"], "left")

    def test_choose_segment_tracks_infers_opposite_side_for_other_speaker(self):
        tracked_detections = [
            (0.0, [{"cx": 510, "fw": 360, "track_id": 0}]),
            (0.5, [{"cx": 535, "fw": 352, "track_id": 0}]),
            (1.0, [{"cx": 540, "fw": 300, "track_id": 0}, {"cx": 1510, "fw": 255, "track_id": 1}]),
            (1.5, [{"cx": 548, "fw": 298, "track_id": 0}, {"cx": 1496, "fw": 260, "track_id": 1}]),
            (2.0, [{"cx": 560, "fw": 296, "track_id": 0}, {"cx": 1488, "fw": 262, "track_id": 1}]),
        ]

        segment_tracks, anchors, sides = vp._choose_segment_tracks(
            segments=[(0.0, 0.9, "SPEAKER_00"), (0.9, 2.2, "SPEAKER_01")],
            tracked_detections=tracked_detections,
            speaker_side={},
            speaker_anchor_x={},
            width=1920,
        )

        self.assertEqual(segment_tracks[0][3], 0)
        self.assertEqual(sides["SPEAKER_00"], "left")
        self.assertEqual(segment_tracks[1][3], 1)
        self.assertEqual(sides["SPEAKER_01"], "right")

    def test_choose_segment_tracks_does_not_infer_opposite_side_for_third_speaker(self):
        tracked_detections = [
            (0.0, [{"cx": 520, "fw": 350, "track_id": 0}]),
            (0.4, [{"cx": 540, "fw": 346, "track_id": 0}]),
            (1.4, [{"cx": 560, "fw": 220, "track_id": 2}]),
            (1.8, [{"cx": 572, "fw": 222, "track_id": 2}, {"cx": 1495, "fw": 350, "track_id": 3}]),
            (2.2, [{"cx": 580, "fw": 226, "track_id": 2}, {"cx": 1484, "fw": 352, "track_id": 3}]),
        ]

        segment_tracks, anchors, sides = vp._choose_segment_tracks(
            segments=[
                (0.0, 0.8, "SPEAKER_00"),
                (0.8, 1.2, "SPEAKER_01"),
                (1.2, 2.4, "SPEAKER_02"),
            ],
            tracked_detections=tracked_detections,
            speaker_side={},
            speaker_anchor_x={},
            width=1920,
        )

        self.assertEqual(segment_tracks[2][3], 2)
        self.assertLess(anchors["SPEAKER_02"], 960)
        self.assertEqual(sides["SPEAKER_02"], "left")

    def test_choose_track_segment_targets_picks_one_stable_target_per_turn(self):
        targets = vp._choose_track_segment_targets(
            segment_tracks=[
                (0.0, 3.0, "SPEAKER_00", 0, True),
                (3.0, 6.0, "SPEAKER_01", 1, True),
            ],
            tracked_detections=[
                (0.2, [{"cx": 320, "fw": 200, "track_id": 0}]),
                (1.0, [{"cx": 336, "fw": 205, "track_id": 0}]),
                (2.0, [{"cx": 344, "fw": 198, "track_id": 0}]),
                (3.2, [{"cx": 1480, "fw": 200, "track_id": 1}]),
                (4.1, [{"cx": 1492, "fw": 205, "track_id": 1}]),
                (5.0, [{"cx": 1500, "fw": 198, "track_id": 1}]),
            ],
            speaker_anchor_x={},
            width=1920,
            crop_w=607,
        )

        self.assertEqual(len(targets), 2)
        self.assertEqual(targets[0][0:2], (0.0, 3.0))
        self.assertEqual(targets[1][0:2], (3.0, 6.0))
        self.assertLess(targets[0][2], 60)
        self.assertGreater(targets[1][2], 1100)
        self.assertEqual(targets[0][3], "SPEAKER_00")
        self.assertEqual(targets[1][3], "SPEAKER_01")

    def test_choose_track_segment_targets_splits_same_turn_on_big_reframed_shift(self):
        targets = vp._choose_track_segment_targets(
            segment_tracks=[
                (0.0, 6.0, "SPEAKER_00", 0, True),
            ],
            tracked_detections=[
                (0.2, [{"cx": 330, "fw": 200, "track_id": 0}]),
                (1.1, [{"cx": 338, "fw": 205, "track_id": 0}]),
                (2.0, [{"cx": 344, "fw": 198, "track_id": 0}]),
                (3.2, [{"cx": 980, "fw": 200, "track_id": 0}]),
                (3.5, [{"cx": 992, "fw": 205, "track_id": 0}]),
                (4.2, [{"cx": 1004, "fw": 198, "track_id": 0}]),
            ],
            speaker_anchor_x={},
            width=1920,
            crop_w=607,
        )

        self.assertEqual(len(targets), 2)
        self.assertEqual(targets[0][0:2], (0.0, 3.2))
        self.assertEqual(targets[1][0:2], (3.2, 6.0))
        self.assertLess(targets[0][2], 80)
        self.assertGreater(targets[1][2], 650)
        self.assertEqual(targets[0][3], "SPEAKER_00")
        self.assertEqual(targets[1][3], "SPEAKER_00")

    def test_choose_track_segment_targets_rejects_edge_hugging_opening_target(self):
        targets = vp._choose_track_segment_targets(
            segment_tracks=[
                (0.0, 4.0, "SPEAKER_00", 0, True),
            ],
            tracked_detections=[
                (0.1, [{"cx": 140, "fw": 180, "track_id": 0}]),
                (0.4, [{"cx": 155, "fw": 182, "track_id": 0}]),
                (0.8, [{"cx": 620, "fw": 190, "track_id": 0}]),
                (1.4, [{"cx": 632, "fw": 194, "track_id": 0}]),
                (2.0, [{"cx": 628, "fw": 192, "track_id": 0}]),
            ],
            speaker_anchor_x={},
            width=1920,
            crop_w=607,
        )

        self.assertEqual(len(targets), 1)
        self.assertGreater(targets[0][2], 250)
        self.assertEqual(targets[0][3], "SPEAKER_00")

    def test_choose_track_segment_targets_rejects_edge_hugging_trailing_target(self):
        targets = vp._choose_track_segment_targets(
            segment_tracks=[
                (0.0, 4.0, "SPEAKER_00", 0, True),
            ],
            tracked_detections=[
                (0.1, [{"cx": 620, "fw": 190, "track_id": 0}]),
                (0.7, [{"cx": 632, "fw": 194, "track_id": 0}]),
                (1.4, [{"cx": 628, "fw": 192, "track_id": 0}]),
                (3.1, [{"cx": 150, "fw": 182, "track_id": 0}]),
                (3.5, [{"cx": 140, "fw": 180, "track_id": 0}]),
            ],
            speaker_anchor_x={},
            width=1920,
            crop_w=607,
        )

        self.assertEqual(len(targets), 1)
        self.assertGreater(targets[0][2], 250)
        self.assertEqual(targets[0][3], "SPEAKER_00")

    def test_choose_track_segment_targets_skips_long_anchor_only_segment(self):
        targets = vp._choose_track_segment_targets(
            segment_tracks=[
                (0.0, 2.0, "SPEAKER_00", 0, True),
                (2.0, 6.0, "SPEAKER_00", None, None),
            ],
            tracked_detections=[
                (0.1, [{"cx": 620, "fw": 190, "track_id": 0}]),
                (0.7, [{"cx": 632, "fw": 194, "track_id": 0}]),
                (1.4, [{"cx": 628, "fw": 192, "track_id": 0}]),
            ],
            speaker_anchor_x={"SPEAKER_00": 140.0},
            width=1920,
            crop_w=607,
        )

        self.assertEqual(len(targets), 1)
        self.assertEqual(targets[0][0:2], (0.0, 2.0))
        self.assertGreater(targets[0][2], 250)
        self.assertEqual(targets[0][3], "SPEAKER_00")

    def test_choose_track_segment_targets_keeps_short_anchor_only_bridge(self):
        targets = vp._choose_track_segment_targets(
            segment_tracks=[
                (0.0, 2.0, "SPEAKER_00", 0, True),
                (2.0, 2.9, "SPEAKER_00", None, None),
            ],
            tracked_detections=[
                (0.1, [{"cx": 620, "fw": 190, "track_id": 0}]),
                (0.7, [{"cx": 632, "fw": 194, "track_id": 0}]),
                (1.4, [{"cx": 628, "fw": 192, "track_id": 0}]),
            ],
            speaker_anchor_x={"SPEAKER_00": 620.0},
            width=1920,
            crop_w=607,
        )

        self.assertEqual(len(targets), 2)
        self.assertEqual(targets[1][0:2], (2.0, 2.9))
        self.assertGreater(targets[1][2], 250)

    def test_build_track_turn_keyframes_uses_short_reframe_then_holds(self):
        keyframes = vp._build_track_turn_keyframes(
            segment_targets=[
                (0.0, 3.0, 0),
                (3.0, 6.0, 1147),
            ],
            default_x=0,
        )

        self.assertEqual(keyframes[0], (0.0, 0))
        self.assertIn((3.0, 0), keyframes)
        self.assertIn((3.3, 1147), keyframes)
        self.assertEqual(len(keyframes), 3)

    def test_build_track_turn_keyframes_reframes_faster_on_same_speaker_layout_shift(self):
        keyframes = vp._build_track_turn_keyframes(
            segment_targets=[
                (0.0, 3.0, 140, "SPEAKER_00"),
                (3.0, 6.0, 1147, "SPEAKER_00"),
            ],
            default_x=140,
        )

        self.assertIn((3.0, 140), keyframes)
        self.assertIn((3.18, 1147), keyframes)

    def test_build_track_turn_keyframes_snaps_out_of_bad_far_left_hold(self):
        keyframes = vp._build_track_turn_keyframes(
            segment_targets=[
                (0.0, 3.0, 0, "SPEAKER_00"),
                (3.0, 6.0, 620, "SPEAKER_00"),
            ],
            default_x=0,
        )

        self.assertIn((2.99, 0), keyframes)
        self.assertIn((3.0, 620), keyframes)
        self.assertNotIn((3.14, 620), keyframes)

    def test_update_tripod_camera_holds_inside_safe_zone(self):
        current = vp._update_tripod_camera(
            current_center_x=960.0,
            target_center_x=1000.0,
            crop_w=607,
            video_width=1920,
            dt=0.1,
        )

        self.assertAlmostEqual(current, 960.0)

    def test_update_tripod_camera_moves_gradually_when_target_is_far(self):
        current = vp._update_tripod_camera(
            current_center_x=960.0,
            target_center_x=1320.0,
            crop_w=607,
            video_width=1920,
            dt=0.1,
        )

        self.assertGreater(current, 960.0)
        self.assertLess(current, 1320.0)

    def test_update_tripod_camera_recenters_on_moderate_offset(self):
        # Offset must exceed the 22% safe zone (607 * 0.22 ≈ 134px)
        current = vp._update_tripod_camera(
            current_center_x=960.0,
            target_center_x=1160.0,
            crop_w=607,
            video_width=1920,
            dt=0.1,
        )

        self.assertGreater(current, 960.0)
        self.assertLess(current, 1160.0)

    def test_choose_camera_speaker_ignores_short_interjection(self):
        speaker, pending, count, switched = vp._choose_camera_speaker(
            transcript_speaker="SPEAKER_01",
            transcript_duration=1.4,
            active_speaker="SPEAKER_00",
            pending_speaker=None,
            pending_count=0,
        )

        self.assertEqual(speaker, "SPEAKER_00")
        self.assertIsNone(pending)
        self.assertEqual(count, 0)
        self.assertFalse(switched)

    def test_choose_camera_speaker_requires_confirmation_for_real_turn_change(self):
        speaker, pending, count, switched = vp._choose_camera_speaker(
            transcript_speaker="SPEAKER_01",
            transcript_duration=4.0,
            active_speaker="SPEAKER_00",
            pending_speaker=None,
            pending_count=0,
        )
        self.assertEqual(speaker, "SPEAKER_00")
        self.assertEqual(pending, "SPEAKER_01")
        self.assertEqual(count, 1)
        self.assertFalse(switched)

        speaker, pending, count, switched = vp._choose_camera_speaker(
            transcript_speaker="SPEAKER_01",
            transcript_duration=4.0,
            active_speaker=speaker,
            pending_speaker=pending,
            pending_count=count,
        )
        self.assertEqual(speaker, "SPEAKER_00")
        self.assertEqual(pending, "SPEAKER_01")
        self.assertEqual(count, 2)
        self.assertFalse(switched)

        speaker, pending, count, switched = vp._choose_camera_speaker(
            transcript_speaker="SPEAKER_01",
            transcript_duration=4.0,
            active_speaker=speaker,
            pending_speaker=pending,
            pending_count=count,
        )
        self.assertEqual(speaker, "SPEAKER_01")
        self.assertIsNone(pending)
        self.assertEqual(count, 0)
        self.assertTrue(switched)

    def test_pick_tracking_face_holds_on_same_speaker_when_single_face_contradicts_anchor(self):
        face, reliable = vp._pick_tracking_face(
            faces=[{"cx": 1180, "fw": 180}],
            speaker="SPEAKER_00",
            speaker_side={"SPEAKER_00": "left"},
            width=1920,
            last_target_x=280,
            last_speaker="SPEAKER_00",
            speaker_anchor_x={"SPEAKER_00": 260},
            has_any_split=True,
        )

        self.assertIsNone(face)
        self.assertFalse(reliable)

    def test_pick_tracking_face_accepts_single_face_on_real_speaker_change(self):
        face, reliable = vp._pick_tracking_face(
            faces=[{"cx": 1180, "fw": 180}],
            speaker="SPEAKER_01",
            speaker_side={"SPEAKER_01": "right"},
            width=1920,
            last_target_x=280,
            last_speaker="SPEAKER_00",
            speaker_anchor_x={"SPEAKER_01": 1160},
            has_any_split=True,
        )

        self.assertEqual(face["cx"], 1180)
        self.assertTrue(reliable)

    def test_pick_tracking_face_uses_side_hint_in_split_screen(self):
        face, reliable = vp._pick_tracking_face(
            faces=[{"cx": 320, "fw": 160}, {"cx": 1420, "fw": 180}],
            speaker="SPEAKER_01",
            speaker_side={"SPEAKER_01": "right"},
            width=1920,
            last_target_x=300,
            last_speaker="SPEAKER_00",
            speaker_anchor_x={"SPEAKER_01": 1400},
            has_any_split=True,
        )

        self.assertEqual(face["cx"], 1420)
        self.assertTrue(reliable)

    def test_choose_segment_targets_prefers_reliable_anchor_over_ambiguous_reaction_shot(self):
        segments = [
            (0.0, 3.0, "SPEAKER_00"),
            (3.0, 6.0, "SPEAKER_01"),
        ]
        timed_crops = [
            (0.5, 0, 20, "SPEAKER_00", True),
            (1.5, 0, 20, "SPEAKER_00", True),
            (3.2, 1147, 40, "SPEAKER_01", True),
            (3.6, 1147, 40, "SPEAKER_01", True),
            (4.7, 0, 20, "SPEAKER_01", False),
            (5.2, 0, 20, "SPEAKER_01", False),
        ]

        targets = vp._choose_segment_targets(
            segments=segments,
            timed_crops=timed_crops,
            speakers=["SPEAKER_00", "SPEAKER_01"],
            default_x=0,
            default_y=20,
            max_crop_x=1374,
            preferred_margin=54,
        )

        self.assertEqual(targets[0], (0.0, 3.0, 0, 20))
        self.assertEqual(targets[1], (3.0, 6.0, 1147, 40))

    def test_choose_segment_targets_penalizes_edge_hugging_opening_frame(self):
        segments = [
            (0.0, 3.0, "SPEAKER_00"),
        ]
        timed_crops = [
            (0.1, 0, 20, "SPEAKER_00", True),
            (0.5, 96, 24, "SPEAKER_00", True),
            (1.0, 110, 25, "SPEAKER_00", True),
        ]

        targets = vp._choose_segment_targets(
            segments=segments,
            timed_crops=timed_crops,
            speakers=["SPEAKER_00"],
            default_x=0,
            default_y=20,
            max_crop_x=1374,
            preferred_margin=54,
        )

        self.assertEqual(targets[0], (0.0, 3.0, 96, 24))

    def test_choose_segment_targets_allows_local_segment_to_override_bad_anchor(self):
        segments = [
            (0.0, 3.0, "SPEAKER_00"),
            (3.0, 6.0, "SPEAKER_01"),
        ]
        timed_crops = [
            (0.2, 0, 20, "SPEAKER_00", True),
            (1.0, 0, 20, "SPEAKER_00", True),
            (4.2, 620, 32, "SPEAKER_01", False),
            (4.8, 640, 34, "SPEAKER_01", False),
            (6.2, 1147, 40, "SPEAKER_01", True),
            (6.6, 1147, 40, "SPEAKER_01", True),
        ]

        targets = vp._choose_segment_targets(
            segments=segments,
            timed_crops=timed_crops,
            speakers=["SPEAKER_00", "SPEAKER_01"],
            default_x=0,
            default_y=20,
            max_crop_x=1374,
            preferred_margin=54,
        )

        self.assertEqual(targets[1], (3.0, 6.0, 620, 32))

    def test_build_transition_keyframes_eases_between_speaker_turns(self):
        x_keyframes, y_keyframes = vp._build_transition_keyframes(
            segment_targets=[
                (0.0, 3.0, 0, 20),
                (3.0, 6.0, 1147, 40),
            ],
            default_x=0,
            default_y=20,
            adj_w=546,
            adjusted_h=972,
        )

        self.assertEqual(x_keyframes[0], (0.0, 0))
        self.assertIn((3.0, 0), x_keyframes)
        self.assertIn((3.38, 1147), x_keyframes)
        self.assertIn((3.0, 20), y_keyframes)
        self.assertIn((3.38, 40), y_keyframes)

    def test_build_cam_expr_uses_quick_reframe_for_moderate_jump(self):
        expr = vp._build_cam_expr(
            keyframes=[(0.0, 100), (1.0, 240)],
            duration=1.0,
            is_split=False,
        )

        self.assertIn("100+((240-100)*((6*(((t-0.000)/0.180))*(((t-0.000)/0.180))*(((t-0.000)/0.180))*(((t-0.000)/0.180))*(((t-0.000)/0.180)))-(15*(((t-0.000)/0.180))*(((t-0.000)/0.180))*(((t-0.000)/0.180))*(((t-0.000)/0.180)))+(10*(((t-0.000)/0.180))*(((t-0.000)/0.180))*(((t-0.000)/0.180)))))", expr)
        self.assertIn("if(between(t\\,0.180\\,1.000)\\,240\\,", expr)

    def test_build_cam_expr_uses_blurred_cut_for_very_large_jump(self):
        expr = vp._build_cam_expr(
            keyframes=[(0.0, 100), (0.18, 420), (1.0, 420)],
            duration=1.0,
            is_split=False,
        )

        self.assertIn("if(between(t\\,0.000\\,0.180)\\,420\\,", expr)
        self.assertNotIn("100+((420-100)", expr)

    def test_build_cam_expr_cuts_split_layout_jumps_without_micro_pan(self):
        expr = vp._build_cam_expr(
            keyframes=[(0.0, 120), (0.20, 360), (1.0, 360)],
            duration=1.0,
            is_split=True,
        )

        # The source already changes layouts here. Do not add an 80ms crop pan
        # on top of it: a direct cut removes the transient seam/wall frames.
        self.assertIn("if(between(t\\,0.000\\,0.200)\\,360\\,", expr)
        self.assertNotIn("120+((360-120)", expr)

    def test_build_motion_blur_filter_targets_only_short_reframes(self):
        blur = vp._build_motion_blur_filter(
            keyframes=[(0.0, 140), (0.18, 620), (1.0, 620), (1.6, 650)],
        )

        self.assertEqual(
            blur,
            ",gblur=sigma=1.6:steps=1:enable='between(t\\,0.000\\,0.260)',gblur=sigma=3.8:steps=2:enable='between(t\\,0.000\\,0.230)'",
        )

    def test_build_motion_zoom_filter_targets_only_short_reframes(self):
        zoom = vp._build_motion_zoom_filter(
            keyframes=[(0.0, 140), (0.18, 620), (1.0, 620), (1.6, 650)],
            target_w=1080,
            target_h=1920,
        )

        self.assertIn("scale=w='iw*(1+0.0180*", zoom)
        self.assertIn("between(t\\,0.000\\,0.180)", zoom)
        self.assertIn("crop=1080:1920:(iw-1080)/2:(ih-1920)/2", zoom)
        self.assertNotIn("between(t\\,1.000\\,1.600)", zoom)

    def test_crop_to_vertical_prefers_sticky_tracker_before_face_map(self):
        transcript_words = [
            {"word": "hi", "start": 0.0, "end": 0.4, "speaker": "SPEAKER_00"},
            {"word": "yo", "start": 0.5, "end": 0.9, "speaker": "SPEAKER_01"},
        ]

        with mock.patch.object(vp, "get_dimensions", return_value=(1920, 1080)), \
             mock.patch.object(vp, "_build_speaker_aware_crop") as speaker_crop, \
             mock.patch.object(vp, "_use_face_map") as face_map_crop, \
             mock.patch.object(vp, "_track_and_crop", return_value="ok.mp4") as track_crop, \
             mock.patch.object(vp, "_run_ffmpeg_with_fallback", return_value="ok.mp4") as runner:
            result = vp.crop_to_vertical(
                input_path="in.mp4",
                output_path="out.mp4",
                strategy="speaker",
                transcript_words=transcript_words,
                clip_start=0.0,
                face_map={"clusters": [{"center_x": 100, "crop_x": 0}], "video_width": 1920},
            )

        self.assertEqual(result, "ok.mp4")
        speaker_crop.assert_not_called()
        face_map_crop.assert_not_called()
        track_crop.assert_called_once()
        runner.assert_not_called()

    def test_crop_to_vertical_prefers_sticky_tracker_for_single_speaker_clip(self):
        transcript_words = [
            {"word": "we", "start": 0.0, "end": 0.2, "speaker": "SPEAKER_03"},
            {"word": "deploy", "start": 0.2, "end": 0.5, "speaker": "SPEAKER_03"},
        ]

        with mock.patch.object(vp, "get_dimensions", return_value=(1920, 1080)), \
             mock.patch.object(vp, "_build_speaker_aware_crop") as speaker_crop, \
             mock.patch.object(vp, "_use_face_map") as face_map_crop, \
             mock.patch.object(vp, "_track_and_crop", return_value="ok.mp4") as track_crop, \
             mock.patch.object(vp, "_run_ffmpeg_with_fallback", return_value="ok.mp4") as runner:
            result = vp.crop_to_vertical(
                input_path="in.mp4",
                output_path="out.mp4",
                strategy="face",
                transcript_words=transcript_words,
                clip_start=1196.0,
                face_map={"clusters": [{"center_x": 100, "crop_x": 0}], "video_width": 1920},
            )

        self.assertEqual(result, "ok.mp4")
        speaker_crop.assert_not_called()
        face_map_crop.assert_not_called()
        track_crop.assert_called_once()
        runner.assert_not_called()

    def test_crop_to_vertical_uses_face_map_when_no_speaker_labels(self):
        with mock.patch.object(vp, "get_dimensions", return_value=(1920, 1080)), \
             mock.patch.object(vp, "_build_speaker_aware_crop") as speaker_crop, \
             mock.patch.object(vp, "_use_face_map", return_value="456") as face_map_crop, \
             mock.patch.object(vp, "_track_and_crop") as track_crop, \
             mock.patch.object(vp, "_run_ffmpeg_with_fallback", return_value="ok.mp4") as runner:
            result = vp.crop_to_vertical(
                input_path="in.mp4",
                output_path="out.mp4",
                strategy="face",
                transcript_words=[{"word": "hi", "start": 0.0, "end": 0.4, "speaker": None}],
                clip_start=0.0,
                face_map={
                    "clusters": [{"center_x": 100, "crop_x": 0}], "video_width": 1920,
                    "speaker_mappings": {"SPEAKER_00": 0},
                },
            )

        self.assertEqual(result, "ok.mp4")
        speaker_crop.assert_not_called()
        face_map_crop.assert_called_once()
        track_crop.assert_not_called()
        runner.assert_called_once()

    def test_crop_to_vertical_tracks_a_cut_whose_face_map_it_scanned_itself(self):
        with mock.patch.object(vp, "get_dimensions", return_value=(1920, 1080)), \
             mock.patch.object(vp, "_use_face_map", return_value="456") as face_map_crop, \
             mock.patch.object(vp, "_track_and_crop", return_value="tracked.mp4") as track_crop, \
             mock.patch.object(vp, "_run_ffmpeg_with_fallback", return_value="ok.mp4") as runner:
            result = vp.crop_to_vertical(
                input_path="in.mp4",
                output_path="out.mp4",
                strategy="speaker",
                transcript_words=[{"word": "hi", "start": 0.0, "end": 0.4}],
                clip_start=0.0,
                face_map={
                    "clusters": [{"center_x": 100, "crop_x": 0}], "video_width": 1920,
                    "speaker_mappings": {},
                },
            )

        self.assertEqual(result, "tracked.mp4")
        track_crop.assert_called_once()
        face_map_crop.assert_not_called()
        runner.assert_not_called()

    def test_crop_to_vertical_falls_back_to_a_scanned_face_map_when_tracking_fails(self):
        with mock.patch.object(vp, "get_dimensions", return_value=(1920, 1080)), \
             mock.patch.object(vp, "_use_face_map", return_value="456") as face_map_crop, \
             mock.patch.object(vp, "_track_and_crop", return_value=None), \
             mock.patch.object(vp, "_run_ffmpeg_with_fallback", return_value="ok.mp4"):
            result = vp.crop_to_vertical(
                input_path="in.mp4",
                output_path="out.mp4",
                strategy="speaker",
                transcript_words=[{"word": "hi", "start": 0.0, "end": 0.4}],
                clip_start=0.0,
                face_map={"clusters": [{"center_x": 100, "crop_x": 0}], "video_width": 1920},
            )

        self.assertEqual(result, "ok.mp4")
        face_map_crop.assert_called_once()

    def _crop(self, strategy, words, face_map=None, keyframes=None, track=None, face_x="456"):
        report = {}
        with mock.patch.object(vp, "get_dimensions", return_value=(1920, 1080)), \
             mock.patch.object(vp, "_use_face_map", return_value=face_x), \
             mock.patch.object(vp, "_track_and_crop", return_value=track) as track_crop, \
             mock.patch.object(vp, "_run_ffmpeg_with_fallback", return_value="ok.mp4"):
            vp.crop_to_vertical(
                input_path="in.mp4",
                output_path="out.mp4",
                strategy=strategy,
                transcript_words=words,
                clip_start=0.0,
                face_map=face_map,
                crop_keyframes=keyframes,
                report=report,
            )
        return report, track_crop

    def test_face_request_with_speaker_labels_runs_and_reports_the_speaker_path(self):
        words = [{"word": "hi", "start": 0.0, "end": 0.4, "speaker": "SPEAKER_00"}]
        for requested in ("face", "speaker"):
            report, track_crop = self._crop(requested, words, track="tracked.mp4")
            self.assertEqual(report, {"strategy_used": "speaker", "shot_cuts": []})
            track_crop.assert_called_once()

    def test_speaker_labels_without_a_face_map_still_use_the_speaker_path(self):
        words = [{"word": "hi", "start": 0.0, "end": 0.4, "speaker": "SPEAKER_01"}]
        report, _ = self._crop("face", words, face_map=None, track="tracked.mp4")
        self.assertEqual(report["strategy_used"], "speaker")

    def test_face_request_without_labels_reports_face_when_tracking_succeeds(self):
        words = [{"word": "hi", "start": 0.0, "end": 0.4, "speaker": None}]
        report, _ = self._crop("face", words, track="tracked.mp4")
        self.assertEqual(report["strategy_used"], "face")

    def test_failed_speaker_track_falls_back_to_the_face_map(self):
        words = [{"word": "hi", "start": 0.0, "end": 0.4, "speaker": "SPEAKER_00"}]
        face_map = {"clusters": [{"center_x": 100, "crop_x": 0}], "video_width": 1920}
        report, track_crop = self._crop("speaker", words, face_map=face_map, track=None)
        self.assertEqual(report["strategy_used"], "face")
        track_crop.assert_called_once()

    def test_everything_failing_reports_center(self):
        words = [{"word": "hi", "start": 0.0, "end": 0.4, "speaker": "SPEAKER_00"}]
        report, track_crop = self._crop("speaker", words, face_map=None, track=None)
        self.assertEqual(report["strategy_used"], "center")
        self.assertEqual(track_crop.call_count, 2)

    def test_center_request_reports_center_without_tracking(self):
        report, track_crop = self._crop("center", [], track="tracked.mp4")
        self.assertEqual(report["strategy_used"], "center")
        track_crop.assert_not_called()

    def test_manual_request_with_keyframes_reports_manual(self):
        keyframes = [{"t": 0.0, "x_pct": 50}]
        with mock.patch.object(vp, "_manual_crop_x_expr", return_value="100"):
            report, _ = self._crop("manual", [], keyframes=keyframes)
        self.assertEqual(report["strategy_used"], "manual")

    def test_manual_keyframes_report_their_jumps_as_shot_cuts(self):
        # Crop 607 wide on 1920: 20% to 80% is a jump, 80% to 82% is a nudge.
        keyframes = [{"t": 0.0, "x_pct": 20}, {"t": 4.0, "x_pct": 80}, {"t": 6.0, "x_pct": 82}]
        with mock.patch.object(vp, "_manual_crop_x_expr", return_value="100"):
            report, _ = self._crop("manual", [], keyframes=keyframes)
        self.assertEqual(report["shot_cuts"], [4.0])

    def test_track_cuts_reach_the_report(self):
        def track(*args, cuts=None, **kwargs):
            cuts.extend([5.0, 2.0])
            return "tracked.mp4"

        with mock.patch.object(vp, "get_dimensions", return_value=(1920, 1080)), \
             mock.patch.object(vp, "_track_and_crop", side_effect=track):
            report = {}
            vp.crop_to_vertical("in.mp4", "out.mp4", strategy="face", report=report)
        self.assertEqual(report, {"strategy_used": "face", "shot_cuts": [2.0, 5.0]})

    def test_manual_without_keyframes_reports_what_it_fell_back_to(self):
        report, _ = self._crop("manual", [], track="tracked.mp4")
        self.assertEqual(report["strategy_used"], "face")

    def test_hardcut_reports_hardcut_when_the_face_map_places_the_frame(self):
        face_map = {"clusters": [{"center_x": 100, "crop_x": 0}], "video_width": 1920}
        report, _ = self._crop("speaker-hardcut", [], face_map=face_map)
        self.assertEqual(report["strategy_used"], "speaker-hardcut")

    def test_report_is_optional(self):
        with mock.patch.object(vp, "get_dimensions", return_value=(1920, 1080)), \
             mock.patch.object(vp, "_run_ffmpeg_with_fallback", return_value="ok.mp4"):
            result = vp.crop_to_vertical("in.mp4", "out.mp4", strategy="center")
        self.assertEqual(result, "ok.mp4")


def _profile(cx, yaw, fw=140):
    return {"cx": float(cx), "cy": 400.0, "fw": fw, "fh": fw * 2, "confidence": 0.9, "yaw": yaw}


class LookRoomCropTests(unittest.TestCase):
    """The Nativity case: a 960x720 stage shot, a 405-wide crop held at
    x=277 while the speaker turns to his left (image left) for seconds."""

    WIDTH, CROP_W = 960, 405

    def test_no_landmarks_leaves_the_crop_exactly_as_it_was(self):
        detections = [(i / 10, [{"cx": 430.0, "cy": 400.0, "fw": 140, "fh": 280}]) for i in range(80)]
        self.assertEqual(vp._look_room_x("277", [(0.0, 277)], detections, self.CROP_W, self.WIDTH), "277")

    def test_a_profile_opens_the_frame_in_front_of_the_face(self):
        detections = (
            [(i / 10, [_profile(530, -0.2)]) for i in range(30)]
            + [(3 + i / 10, [_profile(430, -0.5)]) for i in range(70)]
        )
        expr = vp._look_room_x("277", [(0.0, 277)], detections, self.CROP_W, self.WIDTH)
        self.assertIn("clip(", expr)
        early = _evaluate(expr, 1.0)
        late = _evaluate(expr, 8.0)
        self.assertLess(late, early)
        # The face sits right of centre once it turns, with the open side ahead.
        face_in_crop = (430 - late) / self.CROP_W
        self.assertGreater(face_in_crop, 0.5)
        self.assertLess(face_in_crop, 0.5 + vp_helpers_limit())

    def test_faces_outside_the_crop_are_not_followed(self):
        detections = [(i / 10, [_profile(900, 0.6)]) for i in range(80)]
        self.assertEqual(vp._look_room_x("100", [(0.0, 100)], detections, self.CROP_W, self.WIDTH), "100")

    def test_ffmpeg_accepts_the_expression_in_both_crop_forms(self):
        import shutil
        import subprocess
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            self.skipTest("ffmpeg not on PATH")
        detections = [(i / 10, [_profile(530, 0.0)]) for i in range(10)] + [
            (1 + i / 10, [_profile(430, -0.5)]) for i in range(20)
        ]
        expr = vp._look_room_x("277", [(0.0, 277)], detections, self.CROP_W, self.WIDTH)
        for crop in (f"crop=405:720:{expr}:0", f"crop=405:720:x='{expr}':y=0"):
            result = subprocess.run(
                [ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=960x720:d=3",
                 "-vf", crop, "-f", "null", "-"],
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stderr)


class LookRoomAcrossCutsTests(unittest.TestCase):
    """A two-up cut to the other speaker at 5.0s: +122px of look room before
    it, -122px after. Smoothed over the whole clip, that was a 244px pan in
    the 0.7s before the cut, on a shot that had not changed yet."""

    WIDTH, CROP_W, CUT = 3840, 608, 5.0

    def _offset_path(self):
        left, right = 500, 2500
        half = self.CROP_W / 2
        detections = [
            (i / 10, [_profile(left + half, 0.6)] if i / 10 < self.CUT
             else [_profile(right + half, -0.6)])
            for i in range(100)
        ]
        camera_keys = [(0.0, left), (self.CUT - 0.001, left), (self.CUT, right)]
        base = f"if(lt(t\\,{self.CUT:.3f})\\,{left}\\,{right})"
        expr = vp._look_room_x(base, camera_keys, detections, self.CROP_W, self.WIDTH)
        return lambda t: _evaluate(expr, t) - (left if t < self.CUT else right)

    def test_look_room_steps_with_the_cut(self):
        offset = self._offset_path()
        before = [offset(self.CUT - 0.7 + i * 0.05) for i in range(14)]
        after = [offset(self.CUT + i * 0.05) for i in range(14)]
        self.assertGreater(before[0], 100)
        self.assertLess(after[0], -100)
        self.assertEqual(set(before), {before[0]}, "look room moved before the cut")
        self.assertEqual(set(after), {after[0]}, "look room was still moving after the cut")


class LookRoomAcrossSamePositionCutsTests(unittest.TestCase):
    """A cut between two shots the camera frames at the same x: the tracker
    still writes it as two keys 1ms apart, and the look room must step there."""

    WIDTH, CROP_W, CUT, X = 3840, 608, 5.0, 1500

    def test_look_room_steps_at_a_cut_that_keeps_the_crop_x(self):
        centre = self.X + self.CROP_W / 2
        detections = [
            (i / 10, [_profile(centre, 0.6 if i / 10 < self.CUT else -0.6)])
            for i in range(100)
        ]
        camera_keys = [(0.0, self.X), (self.CUT - 0.001, self.X), (self.CUT, self.X)]
        expr = vp._look_room_x(str(self.X), camera_keys, detections, self.CROP_W, self.WIDTH)
        before = [_evaluate(expr, self.CUT - 0.7 + i * 0.05) for i in range(14)]
        after = [_evaluate(expr, self.CUT + i * 0.05) for i in range(14)]
        self.assertEqual(set(before), {before[0]}, "look room moved before the cut")
        self.assertEqual(set(after), {after[0]}, "look room was still moving after the cut")
        self.assertNotEqual(before[0], after[0])


def vp_helpers_limit():
    from services import face_track_helpers
    return face_track_helpers.LOOK_ROOM_FACE_LIMIT


def _evaluate(expr: str, t: float) -> float:
    py = expr.replace("\\,", ",").replace("if(", "_if(")
    return eval(py, {
        "_if": lambda c, a, b: a if c else b,
        "lt": lambda a, b: a < b,
        "clip": lambda v, lo, hi: min(max(v, lo), hi),
        "t": t,
    })


if __name__ == "__main__":
    unittest.main()

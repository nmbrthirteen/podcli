import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BACKEND_ROOT = os.path.join(ROOT, "backend")
if BACKEND_ROOT not in sys.path:
    sys.path.insert(0, BACKEND_ROOT)

from services import layouts as L


def face(cx, fw=120, cy=300, yaw=0.0):
    return {"cx": cx, "cy": cy, "fw": fw, "fh": int(fw * 1.2), "yaw": yaw}


def frames(pattern, step=0.1):
    """[(t, faces)] from a list of face lists, one per sample."""
    return [(round(i * step, 3), faces) for i, faces in enumerate(pattern)]


class SplitGeometryTests(unittest.TestCase):
    def test_a_tall_frame_stacks_two_halves_around_a_thin_seam(self):
        top, bottom = L.split_boxes(1080, 1920)
        self.assertEqual((top.x, top.y, top.w), (0, 0, 1080))
        self.assertEqual(bottom.w, 1080)
        seam = bottom.y - top.h
        self.assertEqual(seam, L.seam_width(1080, 1920))
        self.assertTrue(8 <= seam <= 16)
        self.assertEqual(bottom.y + bottom.h, 1920)
        self.assertLessEqual(abs(top.h - bottom.h), 2)

    def test_a_wide_frame_sits_them_side_by_side(self):
        left, right = L.split_boxes(1920, 1080)
        self.assertEqual((left.y, left.h, right.y, right.h), (0, 1080, 0, 1080))
        self.assertEqual(right.x + right.w, 1920)
        self.assertGreater(right.x, left.w)

    def test_a_square_frame_sits_them_side_by_side(self):
        self.assertFalse(L.stacks(1080, 1080))
        left, right = L.split_boxes(1080, 1080)
        self.assertEqual(left.h, 1080)
        self.assertEqual(right.x + right.w, 1080)

    def test_every_box_has_even_sides_for_the_encoder(self):
        for dims in ((1080, 1920), (1920, 1080), (1080, 1080)):
            for box in L.split_boxes(*dims):
                self.assertEqual((box.w % 2, box.h % 2, box.x % 2, box.y % 2), (0, 0, 0, 0))

    def test_a_person_crop_matches_the_half_and_puts_the_face_on_the_head_line(self):
        crop_w, crop_h, crop_y = L.person_crop(131, 218, 1080 / 954, 1280, 720, L.SPLIT_FACE_SHARE)
        self.assertAlmostEqual(crop_w / crop_h, 1080 / 954, places=1)
        self.assertAlmostEqual(131 / crop_h, L.SPLIT_FACE_SHARE, places=1)
        self.assertAlmostEqual((218 - crop_y) / crop_h, L.HEAD_LINE, places=1)

    def test_a_small_face_is_not_blown_up_past_the_source(self):
        _, crop_h, _ = L.person_crop(20, 300, 1.1, 1920, 1080, L.SPLIT_FACE_SHARE)
        self.assertGreaterEqual(crop_h, 1080 * L.MIN_CROP_SHARE - 2)

    def test_a_crop_never_leaves_the_source(self):
        crop_w, crop_h, crop_y = L.person_crop(700, 40, 2.0, 1280, 720, L.SPLIT_FACE_SHARE)
        self.assertLessEqual(crop_w, 1280)
        self.assertLessEqual(crop_y + crop_h, 720)
        self.assertGreaterEqual(crop_y, 0)


class InsetGeometryTests(unittest.TestCase):
    def test_the_inset_is_three_tenths_of_the_width_in_a_top_corner(self):
        box = L.inset_box(1080, 1920, "right", 0.8)
        self.assertAlmostEqual(box.w / 1080, 0.30, places=2)
        self.assertAlmostEqual(box.w / box.h, 0.8, places=1)
        self.assertEqual(box.y, 200)
        self.assertEqual(box.x + box.w, 1080 - 120)
        left = L.inset_box(1080, 1920, "left", 0.8)
        self.assertEqual(left.x, 120)

    def test_it_drops_below_a_logo_in_the_same_corner(self):
        box = L.inset_box(1080, 1920, "left", 0.8, logo_corner="left")
        self.assertGreaterEqual(box.y, L.LOGO_INSET + L.LOGO_HEIGHT)
        other = L.inset_box(1080, 1920, "right", 0.8, logo_corner="left")
        self.assertEqual(other.y, 200)

    def test_a_wide_camera_inset_is_sixteen_by_nine(self):
        self.assertAlmostEqual(L.pip_aspect(1080, 1920, wide_shot=True), 16 / 9)
        self.assertAlmostEqual(L.pip_aspect(1080, 1920, wide_shot=False), 0.8)
        self.assertAlmostEqual(L.pip_aspect(1920, 1080, wide_shot=False), 16 / 9)

    def test_the_corner_is_opposite_where_the_subject_faces(self):
        self.assertEqual(L.inset_corner(-0.3), "right")
        self.assertEqual(L.inset_corner(0.3), "left")

    def test_a_frontal_subject_leaves_the_roomier_side(self):
        self.assertEqual(L.inset_corner(0.02, face_offset=60), "left")
        self.assertEqual(L.inset_corner(0.02, face_offset=-60), "right")
        self.assertEqual(L.inset_corner(None), "right")

    def test_the_main_picture_moves_so_the_face_misses_the_inset(self):
        pip = L.Box(636, 200, 324, 404)
        face = L.Box(365, 400, 350, 400)
        dx = L.clear_of_pip(face, pip, 24, 1080)
        self.assertLess(dx, 0)
        self.assertLessEqual(face.x + face.w + dx, pip.x - 24)
        self.assertEqual(L.clear_of_pip(L.Box(365, 700, 350, 400), pip, 24, 1080), 0)
        self.assertEqual(L.clear_of_pip(L.Box(100, 300, 300, 300), pip, 24, 1080), 0)

    def test_a_face_under_a_left_inset_moves_right(self):
        pip = L.Box(120, 200, 324, 404)
        self.assertGreater(L.clear_of_pip(L.Box(400, 400, 300, 300), pip, 24, 1080), 0)

    def test_a_close_up_moves_only_as_far_as_keeps_the_whole_head_in_frame(self):
        pip = L.Box(636, 200, 324, 404)
        face = L.Box(200, 400, 500, 500)
        head = L.Box(100, 300, 700, 700)
        dx = L.clear_of_pip(face, pip, 24, 1080, keep=head)
        self.assertEqual(head.x + dx, 24)

    def test_an_inset_over_the_hair_alone_moves_nothing(self):
        pip = L.Box(636, 200, 324, 404)
        self.assertEqual(L.clear_of_pip(L.Box(300, 700, 480, 500), pip, 24, 1080, keep=L.Box(200, 500, 700, 800)), 0)


class WideGeometryTests(unittest.TestCase):
    def test_a_landscape_source_fills_the_width_and_ends_above_the_captions(self):
        box = L.wide_box(1280, 720, 1080, 1920)
        self.assertEqual((box.x, box.w, box.h), (0, 1080, 608))
        caption_top = 1920 - 460 - L.TWO_LINE_CAPTION
        self.assertLessEqual(box.y + box.h, caption_top)
        self.assertGreaterEqual(box.y, 200)

    def test_a_square_frame_keeps_the_picture_above_its_captions(self):
        box = L.wide_box(1920, 1080, 1080, 1080)
        s = 1080 / 1920
        self.assertLessEqual(box.y + box.h, 1080 - (150 + L.TWO_LINE_CAPTION) * s)

    def test_a_source_the_shape_of_the_frame_fills_it(self):
        self.assertEqual(L.wide_box(1920, 1080, 1920, 1080), L.Box(0, 0, 1920, 1080))

    def test_a_portrait_source_fits_by_height(self):
        box = L.wide_box(720, 1280, 1920, 1080)
        self.assertEqual(box.h, 1080)
        self.assertEqual(box.x, (1920 - box.w) // 2)


class AutoPickTests(unittest.TestCase):
    def test_two_people_on_screen_most_of_the_clip_pick_split(self):
        pattern = ([[face(400), face(1500)]] * 4 + [[face(400)]]) * 20
        self.assertAlmostEqual(L.two_people_share(frames(pattern), 1920), 0.8)
        self.assertEqual(L.pick_layout(frames(pattern), 1920), "split")

    def test_a_cut_to_a_close_up_stays_speaker(self):
        pattern = [[face(400), face(1500)]] * 70 + [[face(960, fw=500)]] * 40
        self.assertGreater(L.two_people_share(frames(pattern), 1920), L.TWO_SHOT_SHARE)
        self.assertEqual(L.pick_layout(frames(pattern), 1920), "speaker")

    def test_a_close_up_before_the_two_shot_stays_speaker(self):
        pattern = [[face(960, fw=500)]] * 40 + [[face(400), face(1500)]] * 70
        self.assertEqual(L.pick_layout(frames(pattern), 1920), "speaker")

    def test_short_gaps_that_add_past_the_limit_stay_speaker(self):
        pattern = ([[face(400), face(1500)]] * 16 + [[face(400)]] * 4) * 5
        self.assertAlmostEqual(L.one_face_time(frames(pattern), 1920), 2.0)
        self.assertEqual(L.pick_layout(frames(pattern), 1920), "speaker")

    def test_detector_blinks_do_not_count_against_split(self):
        pattern = ([[face(400), face(1500)]] * 5 + [[face(400)]]) * 20
        self.assertEqual(L.one_face_time(frames(pattern), 1920), 0.0)
        self.assertEqual(L.pick_layout(frames(pattern), 1920), "split")

    def test_gaps_of_exactly_a_blink_do_not_count_against_split(self):
        # Times like 0.5 and 0.8 subtract to just over 0.3 in floating point.
        missing = [(0.5, 0.8), (1.5, 1.8), (8.0, 8.3), (9.0, 9.3)]
        times = sorted({round(i * 0.1, 1) for i in range(100)} | {t for gap in missing for t in gap})
        detections = [
            (t, [face(400)] if any(a <= t < b for a, b in missing) else [face(400), face(1500)])
            for t in times
        ]
        self.assertEqual(L.one_face_time(detections, 1920), 0.0)
        self.assertEqual(L.pick_layout(detections, 1920), "split")

    def test_gaps_adding_to_exactly_the_limit_still_pick_split(self):
        # 0.5 and 2.2 - 1.7 add to just over 1.0 in floating point.
        missing = [(0.0, 0.5), (1.7, 2.2)]
        times = sorted({round(i * 0.1, 1) for i in range(100)})
        detections = [
            (t, [face(400)] if any(a <= t < b for a, b in missing) else [face(400), face(1500)])
            for t in times
        ]
        self.assertEqual(L.pick_layout(detections, 1920), "split")

    def test_a_gap_just_past_a_blink_still_counts(self):
        pattern = [[face(400), face(1500)]] * 40 + [[face(400)]] * 4 + [[face(400), face(1500)]] * 40
        self.assertAlmostEqual(L.one_face_time(frames(pattern), 1920), 0.4)

    def test_two_people_in_under_six_frames_of_ten_stay_speaker(self):
        pattern = [[face(400), face(1500)]] * 40 + [[face(400)]] * 60
        self.assertAlmostEqual(L.two_people_share(frames(pattern), 1920), 0.4)
        self.assertEqual(L.pick_layout(frames(pattern), 1920), "speaker")

    def test_one_person_stays_speaker(self):
        self.assertEqual(L.pick_layout(frames([[face(960)]] * 100), 1920), "speaker")
        self.assertEqual(L.pick_layout([], 1920), "speaker")

    def test_a_picture_in_picture_is_not_a_second_person(self):
        pattern = [[face(700, fw=400), face(1700, fw=90)]] * 100
        self.assertEqual(L.pick_layout(frames(pattern), 1920), "speaker")

    def test_two_heads_in_one_seat_are_not_two_people(self):
        pattern = [[face(900), face(1050)]] * 100
        self.assertEqual(L.pick_layout(frames(pattern), 1920), "speaker")


class ActiveSpeakerTests(unittest.TestCase):
    def seated(self, sizes, step=0.1):
        """Samples with both seats filled, sizes as (left fw, right fw) per sample."""
        return [(round(i * step, 3), [face(400, a), face(1500, b)]) for i, (a, b) in enumerate(sizes)]

    def test_the_larger_face_starts_active(self):
        runs = L.active_runs_from_presence(self.seated([(100, 160)] * 50), 1920, 5.0)
        self.assertEqual(runs, [(0.0, 5.0, 1)])

    def test_a_lead_of_a_second_does_not_switch(self):
        sizes = [(160, 100)] * 50 + [(100, 160)] * 10 + [(160, 100)] * 50
        runs = L.active_runs_from_presence(self.seated(sizes), 1920, 11.0)
        self.assertEqual(len(runs), 1)

    def test_a_held_lead_switches_once_where_it_began(self):
        sizes = [(160, 100)] * 50 + [(100, 160)] * 60
        runs = L.active_runs_from_presence(self.seated(sizes), 1920, 11.0)
        self.assertEqual([seat for _, _, seat in runs], [0, 1])
        self.assertAlmostEqual(runs[1][0], 5.0, delta=0.6)
        self.assertEqual(runs[0][1], runs[1][0])
        self.assertEqual(runs[-1][1], 11.0)

    def test_faces_that_trade_places_every_two_seconds_never_flicker(self):
        sizes = ([(160, 100)] * 20 + [(100, 160)] * 20) * 6
        runs = L.active_runs_from_presence(self.seated(sizes), 1920, 24.0)
        starts = [a for a, _, _ in runs]
        for a, b in zip(starts, starts[1:]):
            self.assertGreaterEqual(b - a, L.ACTIVE_HOLD)

    def test_no_switch_lands_within_the_hold_of_the_last(self):
        sizes = [(160, 100)] * 10 + [(100, 160)] * 30 + [(160, 100)] * 30
        runs = L.active_runs_from_presence(self.seated(sizes), 1920, 7.0)
        starts = [a for a, _, _ in runs]
        for a, b in zip(starts, starts[1:]):
            self.assertGreaterEqual(b - a, L.ACTIVE_HOLD - 1e-6)

    def test_a_similar_size_face_nearer_the_middle_wins(self):
        central = L.presence_score(face(960, 120), 1920)
        edge = L.presence_score(face(150, 130), 1920)
        self.assertGreater(central, edge)
        self.assertEqual(L.presence_score(None, 1920), 0.0)

    def test_speaker_turns_drive_it_when_they_map_to_seats(self):
        turns = [(0.0, 6.0, "A"), (6.0, 6.8, "B"), (6.8, 12.0, "A"), (12.0, 20.0, "B")]
        runs = L.active_runs_from_turns(turns, {"A": 0, "B": 1}, 20.0)
        self.assertEqual(runs, [(0.0, 12.0, 0), (12.0, 20.0, 1)])

    def test_turns_with_no_seat_fall_back_to_presence(self):
        self.assertIsNone(L.active_runs_from_turns([(0.0, 5.0, "A")], {}, 5.0))

    def test_speaker_turns_come_from_labelled_words_in_clip_time(self):
        words = [
            {"start": 10.0, "end": 10.4, "speaker": "A"},
            {"start": 10.5, "end": 11.0, "speaker": "A"},
            {"start": 11.2, "end": 11.6, "speaker": "B"},
            {"start": 11.7, "end": 12.0},
        ]
        self.assertEqual(L.speaker_turns(words, 10.0, 5.0), [(0.0, 1.0, "A"), (1.2, 1.6, "B")])

    def test_speakers_take_the_seat_nearest_their_face_map_cluster(self):
        face_map = {"clusters": [{"center_x": 1450}, {"center_x": 420}], "speaker_mappings": {"A": 0, "B": 1}}
        self.assertEqual(L.seats_for_speakers(face_map, (400, 1500)), {"A": 1, "B": 0})
        self.assertEqual(L.seats_for_speakers(None, (400, 1500)), {})


class SeatTests(unittest.TestCase):
    def test_faces_go_to_the_nearer_seat_and_strays_are_dropped(self):
        seated = L.seat_faces([(0.0, [face(420), face(1480), face(960)])], (400, 1500))
        held = seated[0][1]
        self.assertEqual((held[0]["cx"], held[1]["cx"]), (420, 1480))

    def test_an_empty_seat_is_none(self):
        held = L.seat_faces([(0.0, [face(1490)])], (400, 1500))[0][1]
        self.assertIsNone(held[0])


class LaneTests(unittest.TestCase):
    def test_each_seat_keeps_to_its_side_of_the_midpoint(self):
        self.assertEqual(L.lanes_between((440, 840), 1280), [(0, 640), (640, 1280)])

    def test_a_crop_stays_inside_its_lane(self):
        keys = L.follow_path([(i / 10, 600.0) for i in range(20)], 400, 1280, lane=(0, 640))
        self.assertTrue(all(x + 400 <= 640 for _, x in keys))

    def test_a_person_wider_than_their_side_is_zoomed_to_fit_it(self):
        faces = [(i / 10, face(300, fw=220, cy=320)) for i in range(30)]
        person = L.frame_person(faces, 1280, 720, 1080 / 954, L.SPLIT_FACE_SHARE, 3.0, lane=(0, 630))
        self.assertLessEqual(person.crop_w, 630)
        self.assertAlmostEqual(person.crop_w / person.crop_h, 1080 / 954, places=1)
        self.assertTrue(all(x + person.crop_w <= 630 for _, x in person.keys))

    def test_a_lane_narrower_than_the_crop_is_ignored(self):
        self.assertEqual(L.fit_lane((0, 300), 400, 1280), (0, 880))
        self.assertEqual(L.fit_lane((640, 1280), 400, 1280), (640, 880))


class PathTests(unittest.TestCase):
    def test_the_camera_cuts_on_a_switch_and_holds_the_old_spot_up_to_it(self):
        points = [(i / 10, 400.0) for i in range(30)] + [(3.0 + i / 10, 1500.0) for i in range(30)]
        keys = L.follow_path(points, 400, 1920, snaps=(3.0,))
        before = [x for t, x in keys if t < 2.99]
        after = [x for t, x in keys if t >= 3.0]
        self.assertTrue(all(x == 200 for x in before))
        self.assertTrue(all(x == 1300 for x in after))
        self.assertEqual(L.path_cuts(keys, 400), [3.0])

    def test_a_still_face_gives_a_still_crop(self):
        keys = L.follow_path([(i / 10, 900.0) for i in range(50)], 400, 1920)
        self.assertEqual(keys, [(0.0, 700)])
        self.assertEqual(L.path_expr(keys, 5.0, 760), "700")
        self.assertEqual(L.path_expr([], 5.0, 760), "760")

    def test_the_active_seat_at_a_time(self):
        runs = [(0.0, 4.0, 1), (4.0, 9.0, 0)]
        self.assertEqual([L.seat_at(runs, t) for t in (0.0, 3.9, 4.0, 8.0)], [1, 1, 0, 0])

    def test_a_step_expression_holds_each_value_through_its_run(self):
        runs = [(0.0, 4.0, 1), (4.0, 9.0, 0)]
        self.assertEqual(L.step_expr(runs, [-80, 60]), "if(lt(t\\,4.000)\\,-80\\,60)")


def shows(expr, t):
    """Whether an ffmpeg enable expression is on at t."""
    names = {"gte": lambda a, b: float(a >= b), "lt": lambda a, b: float(a < b),
             "between": lambda x, a, b: float(a <= x <= b), "t": t}
    return eval(expr.replace("\\,", ","), {"__builtins__": {}}, names) > 0


class PipEnableTests(unittest.TestCase):
    RUNS = [(0.0, 4.0, 0), (4.0, 7.0, 1), (7.0, 10.0, 0)]

    def test_one_inset_shows_on_every_frame_including_switches(self):
        for t in (0.0, 3.999, 4.0, 6.999, 7.0, 9.967, 10.0):
            on = [k for k in (0, 1) if shows(L.pip_enable(self.RUNS, k), t)]
            self.assertEqual(len(on), 1, f"t={t}: insets {on}")

    def test_the_inset_follows_the_runs(self):
        self.assertTrue(shows(L.pip_enable(self.RUNS, 1), 0.0))
        self.assertTrue(shows(L.pip_enable(self.RUNS, 0), 4.0))
        self.assertTrue(shows(L.pip_enable(self.RUNS, 1), 7.0))
        self.assertTrue(shows(L.pip_enable(self.RUNS, 1), 10.0))


class WideInsetTests(unittest.TestCase):
    def render(self, detections, duration):
        from services import video_processor as vp

        report = {}
        with mock.patch.object(L, "_source_dims", return_value=(1920, 1080)), \
             mock.patch.object(L, "_fps", return_value=30.0), \
             mock.patch.object(L, "_mask_inputs", return_value=[]), \
             mock.patch.object(vp, "_scale", return_value="scale=10:10"), \
             mock.patch.object(L, "_encode", return_value="out.mp4") as encode:
            L.render_inset("in.mp4", "out.mp4", (1080, 1920), detections, duration, report,
                           cameras={"wide": [L.Piece("wide.mp4", 0.0, duration)]})
        return report, encode.call_args.args[1]

    def test_two_similar_faces_trading_size_do_not_swap_the_main_person(self):
        pattern = [[face(400, 120), face(1500, 126)], [face(400, 126), face(1500, 120)]] * 40
        report, _ = self.render(frames(pattern, step=0.25), 20.0)
        self.assertEqual(report["layout_used"], "inset")
        self.assertEqual(report["shot_cuts"], [])

    def test_the_main_person_follows_the_held_active_speaker(self):
        pattern = [[face(400, 160), face(1500, 100)]] * 40 + [[face(400, 100), face(1500, 160)]] * 40
        report, graph = self.render(frames(pattern, step=0.25), 20.0)
        self.assertEqual(len(report["shot_cuts"]), 1)
        self.assertAlmostEqual(report["shot_cuts"][0], 10.0, delta=0.5)

class InsetMaskTests(unittest.TestCase):
    def frame_count(self, fps, seconds):
        """Frames out of the inset's mask chain over a source of this rate and length."""
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            self.skipTest("ffmpeg not on PATH")
        try:
            import cv2  # noqa: F401
        except ImportError:
            self.skipTest("OpenCV not installed")
        box = L.Box(10, 10, 80, 60)
        with tempfile.TemporaryDirectory() as folder:
            graph = ";".join([
                "[0:v]split[m][s]",
                *L._pip_chain("[s]scale=80:60,", "[1:v]", "[2:v]", "pip0"),
                "[m][pip0]overlay=10:10:shortest=1[v]",
            ])
            result = subprocess.run(
                [ffmpeg, "-v", "error", "-f", "lavfi", "-i", f"testsrc2=s=320x240:r={fps}:d={seconds}",
                 *L._mask_inputs(box, folder, seconds, fps),
                 "-filter_complex", graph, "-map", "[v]", "-f", "framemd5", "-"],
                capture_output=True, text=True, timeout=60,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        return sum(1 for line in result.stdout.splitlines() if line and not line.startswith("#"))

    def test_the_inset_keeps_every_frame_at_30_fps(self):
        self.assertEqual(self.frame_count(30, 2.1), 63)

    def test_the_inset_keeps_every_frame_at_60_fps(self):
        self.assertEqual(self.frame_count(60, 2.0), 120)


class RescalePersonTests(unittest.TestCase):
    def test_a_4k_crop_fits_a_1080p_camera_at_the_same_aspect(self):
        person = L.Person(2398, 2118, 20, "100", [])
        fitted = L.rescale_person(person, (3840, 2160), (1920, 1080))
        self.assertLessEqual(fitted.crop_w, 1920)
        self.assertLessEqual(fitted.crop_h, 1080)
        self.assertLessEqual(fitted.crop_y + fitted.crop_h, 1080)
        self.assertAlmostEqual(fitted.crop_w / fitted.crop_h, 2398 / 2118, places=2)

    def test_a_crop_too_big_for_the_camera_shrinks_to_fit(self):
        person = L.Person(1600, 1400, 0, "0", [])
        fitted = L.rescale_person(person, (1920, 1440), (1920, 1080))
        self.assertLessEqual(fitted.crop_h, 1080)
        self.assertAlmostEqual(fitted.crop_w / fitted.crop_h, 1600 / 1400, places=2)

    def test_an_equal_camera_keeps_the_crop(self):
        person = L.Person(1200, 1060, 10, "50", [])
        self.assertIs(L.rescale_person(person, (1920, 1080), (1920, 1080)), person)


class CamerasForTests(unittest.TestCase):
    def test_auto_split_and_inset_look_up_the_cameras(self):
        for layout in ("auto", "split", "inset"):
            with mock.patch.object(L, "multicam_cameras", return_value={"wide": None}) as lookup:
                self.assertEqual(L.cameras_for(layout, "ep.mp4", []), {"wide": None})
                lookup.assert_called_once_with("ep.mp4", [])

    def test_speaker_and_wide_skip_the_lookup(self):
        for layout in ("speaker", "wide"):
            with mock.patch.object(L, "multicam_cameras") as lookup:
                self.assertIsNone(L.cameras_for(layout, "ep.mp4", []))
                lookup.assert_not_called()


class FrameClipTests(unittest.TestCase):
    def test_an_unknown_layout_is_refused(self):
        with self.assertRaises(ValueError):
            L.frame_clip("in.mp4", "out.mp4", layout="grid", target_dims=(1080, 1920), reframe=True, report={})

    def test_a_failing_face_detector_falls_back_to_speaker(self):
        from services import video_processor as vp

        report = {}
        with mock.patch.object(L, "_source_dims", return_value=(1920, 1080)), \
             mock.patch.object(vp, "sample_clip_faces", side_effect=RuntimeError("detector")), \
             mock.patch.object(vp, "crop_to_vertical", return_value="out.mp4") as crop:
            out = L.frame_clip("in.mp4", "out.mp4", layout="auto", target_dims=(1080, 1920),
                               reframe=True, report=report)
        self.assertEqual(out, "out.mp4")
        self.assertEqual(report["layout_used"], "speaker")
        self.assertIsNone(crop.call_args.kwargs["sampled"])

    def split_with_cameras(self, **patches):
        from services import video_processor as vp

        report = {}
        cameras = {"people": [[L.Piece("a.mp4", 0.0, 5.0)], [L.Piece("b.mp4", 0.0, 5.0)]]}
        with mock.patch.object(L, "_source_dims", return_value=(1920, 1080)), \
             mock.patch.object(L, "_fps", return_value=30.0), \
             mock.patch.object(vp, "sample_clip_faces", return_value=([], 5.0)), \
             mock.patch.object(vp, "crop_to_vertical", return_value="speaker.mp4"), \
             mock.patch.multiple(L, **patches):
            out = L.frame_clip("in.mp4", "out.mp4", layout="split", target_dims=(1080, 1920),
                               reframe=True, report=report, cameras=cameras)
        return out, report

    def test_a_camera_detector_failure_on_split_falls_back_to_speaker(self):
        out, report = self.split_with_cameras(sample_pieces=mock.Mock(side_effect=RuntimeError("detector")))
        self.assertEqual(out, "speaker.mp4")
        self.assertEqual(report["layout_used"], "speaker")
        self.assertIn("split", report["layout_warning"])

    def test_a_split_encode_failure_still_raises(self):
        with self.assertRaises(RuntimeError):
            self.split_with_cameras(sample_pieces=mock.Mock(return_value=[]),
                                    _encode=mock.Mock(side_effect=RuntimeError("encode")))

    def test_an_inset_with_no_faces_spans_the_whole_clip(self):
        from services import media_probe
        from services import video_processor as vp

        with mock.patch.object(L, "_source_dims", return_value=(1920, 1080)), \
             mock.patch.object(vp, "sample_clip_faces", return_value=None), \
             mock.patch.object(media_probe, "get_media_duration_seconds", return_value=7.5), \
             mock.patch.object(L, "render_inset", return_value="out.mp4") as inset:
            L.frame_clip("in.mp4", "out.mp4", layout="inset", target_dims=(1080, 1920),
                         reframe=True, report={}, cameras={"wide": ["piece"]})
        self.assertEqual(inset.call_args.args[4], 7.5)


if __name__ == "__main__":
    unittest.main()

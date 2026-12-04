"""Tests for backend.services.encoder flag helpers."""

import os
import sys
import unittest
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BACKEND_ROOT = os.path.join(ROOT, "backend")
if BACKEND_ROOT not in sys.path:
    sys.path.insert(0, BACKEND_ROOT)

from services import encoder


class GetEncoderFlagsTests(unittest.TestCase):
    def test_returns_expected_flags_per_encoder(self):
        # videotoolbox (macOS)
        flags = encoder._get_encoder_flags("h264_videotoolbox")
        self.assertIn("h264_videotoolbox", flags)
        self.assertIn("-b:v", flags)

        # nvenc (NVIDIA)
        flags = encoder._get_encoder_flags("h264_nvenc")
        self.assertIn("h264_nvenc", flags)
        self.assertIn("-cq", flags)

        # amf (AMD)
        flags = encoder._get_encoder_flags("h264_amf")
        self.assertIn("h264_amf", flags)

        # qsv (Intel QuickSync)
        flags = encoder._get_encoder_flags("h264_qsv")
        self.assertIn("h264_qsv", flags)

        # libx264 software fallback
        flags = encoder._get_encoder_flags("libx264")
        self.assertIn("libx264", flags)
        self.assertIn("-crf", flags)

    def test_unknown_encoder_falls_back_to_libx264(self):
        flags = encoder._get_encoder_flags("mystery_encoder_xyz")
        # Should return the libx264 flag set, not an empty list or error
        self.assertIn("libx264", flags)
        self.assertIn("-crf", flags)

    def test_all_flag_lists_start_with_c_v(self):
        # Every encoder profile must specify -c:v as its first pair
        for name in ["h264_videotoolbox", "h264_nvenc", "h264_amf",
                     "h264_qsv", "libx264"]:
            flags = encoder._get_encoder_flags(name)
            self.assertEqual(flags[0], "-c:v")
            self.assertTrue(flags[1].startswith("h264") or flags[1] == "libx264")


class DeliveryFlagsTests(unittest.TestCase):
    def _value(self, flags, key):
        return flags[flags.index(key) + 1]

    def test_libx264_delivery_is_crf_with_a_bitrate_cap(self):
        flags = encoder._get_encoder_flags("libx264")
        self.assertEqual(self._value(flags, "-crf"), "18")
        self.assertEqual(self._value(flags, "-maxrate"), "12M")
        self.assertEqual(self._value(flags, "-bufsize"), "24M")
        self.assertEqual(self._value(flags, "-profile:v"), "high")
        self.assertEqual(self._value(flags, "-pix_fmt"), "yuv420p")

    def test_videotoolbox_delivery_is_no_longer_a_fixed_6m(self):
        flags = encoder._get_encoder_flags("h264_videotoolbox")
        self.assertEqual(self._value(flags, "-b:v"), "10M")
        self.assertEqual(self._value(flags, "-maxrate"), "12M")

    def test_encoder_flags_leave_colour_tags_to_the_frames(self):
        # ffmpeg 7 encoders take the tags from the first frame and ignore
        # these options, so stating them here would be a claim, not a fact.
        for name in ["h264_videotoolbox", "h264_nvenc", "libx264"]:
            flags = encoder._get_encoder_flags(name)
            for key in ("-color_primaries", "-color_trc", "-colorspace"):
                self.assertNotIn(key, flags)


class IntermediateFlagsTests(unittest.TestCase):
    def test_near_lossless_software_on_every_platform(self):
        flags = encoder.intermediate_x264_flags()
        self.assertEqual(flags[:2], ["-c:v", "libx264"])
        self.assertEqual(flags[flags.index("-crf") + 1], encoder.INTERMEDIATE_CRF)
        self.assertLessEqual(int(encoder.INTERMEDIATE_CRF), 12)
        self.assertIn("yuv420p", flags)
        self.assertNotIn("-maxrate", flags)

    def test_intermediate_is_finer_than_delivery(self):
        delivery = encoder._get_encoder_flags("libx264")
        crf = int(delivery[delivery.index("-crf") + 1])
        self.assertLess(int(encoder.INTERMEDIATE_CRF), crf)


class ScaleFilterTests(unittest.TestCase):
    def test_lanczos_never_the_bicubic_default(self):
        vf = encoder.scale_filter(1080, 1920)
        self.assertTrue(vf.startswith("scale=1080:1920:flags=lanczos"))
        self.assertIn("accurate_rnd", vf)
        self.assertIn("full_chroma_int", vf)
        self.assertNotIn("bicubic", vf)

    def test_converts_the_source_matrix_to_bt709(self):
        vf = encoder.scale_filter(1080, 1920, "bt601")
        self.assertIn("in_color_matrix=bt601", vf)
        self.assertIn("out_color_matrix=bt709", vf)
        self.assertIn("out_range=tv", vf)

    def test_frames_are_tagged_bt709_in_all_three_places(self):
        tags = encoder.scale_filter(1080, 1920).split(",")[-1]
        self.assertTrue(tags.startswith("setparams="))
        for field in ("color_primaries=bt709", "color_trc=bt709", "colorspace=bt709", "range=tv"):
            self.assertIn(field, tags)

    def test_options_stay_inside_the_scale(self):
        vf = encoder.scale_filter(1080, 1920, "bt709", "force_original_aspect_ratio=decrease")
        scale, tags = vf.split(",")
        self.assertIn(":force_original_aspect_ratio=decrease:", scale)
        self.assertTrue(tags.startswith("setparams="))

    def test_ffmpeg_accepts_the_filter(self):
        import shutil
        import subprocess
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            self.skipTest("ffmpeg not on PATH")
        vf = "crop=405:720:0:0," + encoder.scale_filter(1080, 1920, "bt601")
        result = subprocess.run(
            [ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=960x720:d=0.1",
             "-vf", vf, "-f", "null", "-"],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


class GetVideoEncodeFlagsTests(unittest.TestCase):
    def test_uses_detect_encoders_best_flags(self):
        fake_flags = ["-c:v", "h264_videotoolbox", "-b:v", "6M"]
        with mock.patch.object(
            encoder, "detect_encoders", return_value={"best_flags": fake_flags}
        ):
            self.assertEqual(encoder.get_video_encode_flags(), fake_flags)

    def test_falls_back_when_detect_encoders_raises(self):
        with mock.patch.object(encoder, "detect_encoders", side_effect=RuntimeError("boom")):
            flags = encoder.get_video_encode_flags()
            # Absolute fallback: must always return something usable
            self.assertIn("libx264", flags)
            self.assertIn("-crf", flags)
            self.assertIn("-maxrate", flags)


class GetEncoderInfoTests(unittest.TestCase):
    def setUp(self):
        # Isolate the on-disk cache so each test exercises detect_encoders directly.
        import tempfile
        self._tmpdir = tempfile.TemporaryDirectory()
        self._cache_path = os.path.join(self._tmpdir.name, "encoder.json")
        self._cache_patch = mock.patch.object(
            encoder, "_encoder_cache_path", return_value=self._cache_path
        )
        self._cache_patch.start()

    def tearDown(self):
        self._cache_patch.stop()
        self._tmpdir.cleanup()

    def test_returns_detect_encoders_output_on_success(self):
        fake_info = {"available": ["libx264", "h264_nvenc"], "best": "h264_nvenc"}
        with mock.patch.object(encoder, "detect_encoders", return_value=fake_info):
            self.assertEqual(encoder.get_encoder_info(), fake_info)

    def test_returns_libx264_fallback_on_failure(self):
        with mock.patch.object(encoder, "detect_encoders", side_effect=OSError("no ffmpeg")):
            info = encoder.get_encoder_info()
            self.assertEqual(info["best"], "libx264")
            self.assertIn("libx264", info["available"])
            self.assertIn("libx264", info["best_flags"])

    def test_caches_result_between_calls(self):
        fake_info = {"available": ["libx264", "h264_nvenc"], "best": "h264_nvenc"}
        with mock.patch.object(encoder, "detect_encoders", return_value=fake_info) as detect:
            encoder.get_encoder_info()
            encoder.get_encoder_info()
            self.assertEqual(detect.call_count, 1)


if __name__ == "__main__":
    unittest.main()

"""Tests for backend.services.media_probe: extracted ffmpeg helpers."""

import os
import sys
import unittest
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BACKEND_ROOT = os.path.join(ROOT, "backend")
if BACKEND_ROOT not in sys.path:
    sys.path.insert(0, BACKEND_ROOT)

from services import media_probe


class ParseDurationSecondsTests(unittest.TestCase):
    def test_valid_numeric_string(self):
        self.assertEqual(media_probe.parse_duration_seconds("12.5"), 12.5)

    def test_valid_float(self):
        self.assertEqual(media_probe.parse_duration_seconds(30.0), 30.0)

    def test_rejects_nan(self):
        self.assertIsNone(media_probe.parse_duration_seconds("nan"))
        self.assertIsNone(media_probe.parse_duration_seconds(float("nan")))

    def test_rejects_infinity(self):
        self.assertIsNone(media_probe.parse_duration_seconds(float("inf")))
        self.assertIsNone(media_probe.parse_duration_seconds("inf"))

    def test_rejects_zero_and_negative(self):
        self.assertIsNone(media_probe.parse_duration_seconds(0))
        self.assertIsNone(media_probe.parse_duration_seconds(-5))

    def test_rejects_non_parsable(self):
        self.assertIsNone(media_probe.parse_duration_seconds("N/A"))
        self.assertIsNone(media_probe.parse_duration_seconds(None))
        self.assertIsNone(media_probe.parse_duration_seconds(""))


class GetMediaDurationSecondsTests(unittest.TestCase):
    def test_uses_format_duration_when_valid(self):
        fake_info = {"format": {"duration": "42.5"}, "streams": []}
        with mock.patch.object(media_probe, "get_video_info", return_value=fake_info):
            self.assertEqual(
                media_probe.get_media_duration_seconds("/fake.mp4"), 42.5
            )

    def test_prefers_max_of_format_and_streams(self):
        fake_info = {
            "format": {"duration": "30.0"},
            "streams": [
                {"duration": "29.5"},
                {"duration": "31.0"},  # slightly longer stream
            ],
        }
        with mock.patch.object(media_probe, "get_video_info", return_value=fake_info):
            self.assertEqual(
                media_probe.get_media_duration_seconds("/fake.mp4"), 31.0
            )

    def test_falls_back_to_default_when_all_invalid(self):
        fake_info = {
            "format": {"duration": "N/A"},
            "streams": [{"duration": "N/A"}],
        }
        with mock.patch.object(media_probe, "get_video_info", return_value=fake_info):
            self.assertEqual(
                media_probe.get_media_duration_seconds("/fake.mp4", default=99.0),
                99.0,
            )

    def test_falls_back_when_probe_raises(self):
        with mock.patch.object(
            media_probe, "get_video_info", side_effect=RuntimeError("ffprobe failed")
        ):
            self.assertEqual(
                media_probe.get_media_duration_seconds("/fake.mp4", default=7.0),
                7.0,
            )


class HasAudioStreamTests(unittest.TestCase):
    def test_detects_audio(self):
        info = {"streams": [{"codec_type": "video"}, {"codec_type": "audio"}]}
        with mock.patch.object(media_probe, "get_video_info", return_value=info):
            self.assertTrue(media_probe.has_audio_stream("/fake.mp4"))

    def test_detects_no_audio(self):
        info = {"streams": [{"codec_type": "video"}]}
        with mock.patch.object(media_probe, "get_video_info", return_value=info):
            self.assertFalse(media_probe.has_audio_stream("/fake.mp4"))

    def test_assumes_yes_on_probe_failure(self):
        # Defensive default: pipeline should still try audio filters
        with mock.patch.object(
            media_probe, "get_video_info", side_effect=RuntimeError("boom")
        ):
            self.assertTrue(media_probe.has_audio_stream("/fake.mp4"))


class GetDimensionsTests(unittest.TestCase):
    def test_returns_first_video_stream_dimensions(self):
        info = {
            "streams": [
                {"codec_type": "audio"},
                {"codec_type": "video", "width": 1920, "height": 1080},
            ]
        }
        with mock.patch.object(media_probe, "get_video_info", return_value=info):
            self.assertEqual(
                media_probe.get_dimensions("/fake.mp4"), (1920, 1080)
            )

    def test_raises_when_no_video_stream(self):
        info = {"streams": [{"codec_type": "audio"}]}
        with mock.patch.object(media_probe, "get_video_info", return_value=info):
            with self.assertRaises(ValueError):
                media_probe.get_dimensions("/fake.mp4")


class ColorMatrixTests(unittest.TestCase):
    def test_tagged_streams_map_to_scale_names(self):
        self.assertEqual(media_probe.color_matrix_for("smpte170m", 720), "bt601")
        self.assertEqual(media_probe.color_matrix_for("bt470bg", 576), "bt601")
        self.assertEqual(media_probe.color_matrix_for("bt709", 480), "bt709")
        self.assertEqual(media_probe.color_matrix_for("bt2020nc", 2160), "bt2020")

    def test_untagged_streams_follow_their_size(self):
        self.assertEqual(media_probe.color_matrix_for(None, 480), "bt601")
        self.assertEqual(media_probe.color_matrix_for("unknown", 576), "bt601")
        self.assertEqual(media_probe.color_matrix_for("", 720), "bt709")
        self.assertEqual(media_probe.color_matrix_for(None, 1080), "bt709")

    def test_unprobeable_height_assumes_hd(self):
        self.assertEqual(media_probe.color_matrix_for(None, 0), "bt709")

    def test_hlg_and_pq_are_hdr(self):
        self.assertEqual(media_probe.hdr_transfer_for("arib-std-b67", "bt2020"), "arib-std-b67")
        self.assertEqual(media_probe.hdr_transfer_for("smpte2084", "bt2020"), "smpte2084")

    def test_bt2020_primaries_need_the_gamut_converted(self):
        self.assertEqual(media_probe.hdr_transfer_for("bt2020-10", "bt2020"), "bt2020-10")
        self.assertEqual(media_probe.hdr_transfer_for(None, "bt2020"), "bt2020-10")

    def test_color_range_reads_full_and_defaults_to_tv(self):
        for tag, want in (("pc", "pc"), ("jpeg", "pc"), ("tv", "tv"), (None, "tv")):
            with mock.patch.object(media_probe, "_source_color", return_value={"color_range": tag}):
                self.assertEqual(media_probe.source_color_range("x.mp4"), want)

    def test_sdr_needs_no_tone_map(self):
        self.assertIsNone(media_probe.hdr_transfer_for("bt709", "bt709"))
        self.assertIsNone(media_probe.hdr_transfer_for("smpte170m", "smpte170m"))
        self.assertIsNone(media_probe.hdr_transfer_for(None, None))


class RunFfmpegWithFallbackTests(unittest.TestCase):
    def test_intermediate_encodes_use_the_near_lossless_flags(self):
        from services import encoder
        ok = mock.Mock(returncode=0, stdout="", stderr="")
        with mock.patch.object(media_probe, "proc_run", return_value=ok) as run:
            media_probe.run_ffmpeg_with_fallback(
                ["ffmpeg", "-y", "-i", "in.mp4"], ["-an"], "out.mp4",
                duration_s=1.0, intermediate=True,
            )
        cmd = run.call_args.args[0]
        flags = encoder.intermediate_x264_flags()
        self.assertEqual(cmd[4:4 + len(flags)], flags)

    def test_delivery_encodes_use_the_detected_encoder(self):
        ok = mock.Mock(returncode=0, stdout="", stderr="")
        with mock.patch.object(media_probe, "proc_run", return_value=ok) as run, \
                mock.patch.object(media_probe, "get_video_encode_flags", return_value=["-c:v", "x"]):
            media_probe.run_ffmpeg_with_fallback(
                ["ffmpeg", "-y", "-i", "in.mp4"], ["-an"], "out.mp4", duration_s=1.0,
            )
        self.assertEqual(run.call_args.args[0][4:6], ["-c:v", "x"])


class VideoProcessorReExportsTests(unittest.TestCase):
    """Regression guard: video_processor must continue to expose the
    helpers under their original names so older imports and test mocks
    don't break."""

    def test_video_processor_reexports_helpers(self):
        from services import video_processor as vp
        self.assertIs(vp.get_video_info, media_probe.get_video_info)
        self.assertIs(vp.get_dimensions, media_probe.get_dimensions)
        self.assertIs(vp._has_audio_stream, media_probe.has_audio_stream)
        self.assertIs(
            vp._parse_duration_seconds, media_probe.parse_duration_seconds
        )
        self.assertIs(
            vp._get_media_duration_seconds, media_probe.get_media_duration_seconds
        )
        self.assertIs(
            vp._run_ffmpeg_with_fallback, media_probe.run_ffmpeg_with_fallback
        )

    def test_video_processor_still_exposes_cpu_flags_and_timeout(self):
        from services import video_processor as vp
        self.assertEqual(vp.CPU_FLAGS, media_probe.CPU_FLAGS)
        self.assertEqual(vp._FFMPEG_TIMEOUT, media_probe.FFMPEG_TIMEOUT)


class CpuFlagsAndTimeoutTests(unittest.TestCase):
    def test_cpu_recovery_keeps_the_delivery_ceiling(self):
        from services import encoder
        old = os.environ.get("PODCLI_QUALITY")
        try:
            for quality in media_probe.QUALITY_PRESETS:
                os.environ["PODCLI_QUALITY"] = quality
                flags = media_probe.cpu_flags()
                self.assertEqual(flags[flags.index("-maxrate") + 1], encoder.DELIVERY_MAXRATE)
                self.assertEqual(flags[flags.index("-bufsize") + 1], encoder.DELIVERY_BUFSIZE)
                self.assertEqual(
                    flags[flags.index("-crf") + 1], media_probe.QUALITY_PRESETS[quality]["crf"],
                )
        finally:
            if old is None:
                os.environ.pop("PODCLI_QUALITY", None)
            else:
                os.environ["PODCLI_QUALITY"] = old

    def test_a_failed_hw_delivery_encode_retries_under_the_ceiling(self):
        from services import encoder
        fail = mock.Mock(returncode=1, stdout="", stderr="hw broke")
        ok = mock.Mock(returncode=0, stdout="", stderr="")
        with mock.patch.object(media_probe, "proc_run", side_effect=[fail, ok]) as run, \
                mock.patch.object(media_probe, "get_video_encode_flags",
                                  return_value=["-c:v", "h264_videotoolbox"]):
            media_probe.run_ffmpeg_with_fallback(
                ["ffmpeg", "-y", "-i", "in.mp4"], ["-an"], "out.mp4", duration_s=1.0,
            )
        retry = run.call_args_list[1].args[0]
        self.assertIn("libx264", retry)
        self.assertEqual(retry[retry.index("-maxrate") + 1], encoder.DELIVERY_MAXRATE)

    def test_cpu_flags_follow_podcli_quality(self):
        old = os.environ.get("PODCLI_QUALITY")
        try:
            os.environ["PODCLI_QUALITY"] = "max"
            flags = media_probe.cpu_flags()
            self.assertEqual(flags[flags.index("-crf") + 1], "14")
            self.assertEqual(flags[flags.index("-preset") + 1], "slower")
            os.environ["PODCLI_QUALITY"] = "high"
            flags = media_probe.cpu_flags()
            self.assertEqual(flags[flags.index("-crf") + 1], "18")
        finally:
            if old is None:
                os.environ.pop("PODCLI_QUALITY", None)
            else:
                os.environ["PODCLI_QUALITY"] = old

    def test_ffmpeg_timeout_scales_with_duration(self):
        self.assertEqual(media_probe.ffmpeg_timeout(), 300)
        self.assertGreater(media_probe.ffmpeg_timeout(40), 300)
        self.assertLessEqual(media_probe.ffmpeg_timeout(10_000), 7200)

    def test_stream_durations(self):
        info = {
            "streams": [
                {"codec_type": "video", "duration": "39.4"},
                {"codec_type": "audio", "duration": "32.8"},
            ]
        }
        with mock.patch.object(media_probe, "get_video_info", return_value=info):
            self.assertEqual(media_probe.stream_durations("/fake.mp4"), (39.4, 32.8))

    def test_align_av_skips_when_streams_agree(self):
        with mock.patch.object(media_probe, "stream_durations", return_value=(33.0, 32.95)):
            self.assertEqual(media_probe.align_av_duration("/fake.mp4"), "/fake.mp4")


if __name__ == "__main__":
    unittest.main()

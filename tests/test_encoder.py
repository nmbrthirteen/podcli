"""Tests for backend.services.encoder flag helpers."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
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


class HdrSourceTests(unittest.TestCase):
    """An iPhone HLG clip: bt2020nc / arib-std-b67 / bt2020, 10-bit."""

    def test_sdr_scale_is_exactly_what_it_was(self):
        self.assertEqual(
            encoder.scale_filter(1080, 1920, "bt601"),
            "scale=1080:1920:flags=lanczos+full_chroma_int:in_color_matrix=bt601"
            ":out_color_matrix=bt709:out_range=tv," + encoder.BT709_FRAMES,
        )

    def test_hdr_is_tone_mapped_before_the_scale(self):
        lut_chain = "scale=in_color_matrix=bt2020:in_range=tv,format=gbrp16le,lut3d=file="
        cases = (
            (True, "arib-std-b67", "zscale=tin=arib-std-b67:"),
            (False, "arib-std-b67", lut_chain),
            (False, "smpte2084", lut_chain),
            (False, "bt2020-10", "colorspace=all=bt709:iall=bt2020,"),
        )
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(encoder.paths, {"cache": td}):
            for has_zscale, transfer, first in cases:
                with mock.patch.object(encoder, "ffmpeg_has_filter", return_value=has_zscale):
                    vf = encoder.scale_filter(1080, 1920, "bt2020", hdr_transfer=transfer)
                self.assertTrue(vf.startswith(first), vf)
                # The tone map already hands the scale 709 frames.
                self.assertIn("in_color_matrix=bt709", vf)
                self.assertTrue(vf.endswith(encoder.BT709_FRAMES))

    def test_the_lut_chain_reads_the_source_range(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(encoder.paths, {"cache": td}), \
                mock.patch.object(encoder, "ffmpeg_has_filter", return_value=False):
            vf = encoder.hdr_to_sdr_filter("smpte2084", "pc")
            self.assertTrue(vf.startswith("scale=in_color_matrix=bt2020:in_range=pc,"), vf)
            cube = next(Path(td, "color").glob("smpte2084-*.cube")).as_posix()
            self.assertIn(f"lut3d=file={encoder.filter_path(cube)},", vf)
            self.assertTrue(vf.endswith("scale=out_color_matrix=bt709:out_range=tv,format=yuv420p"))

    def test_a_windows_drive_letter_is_escaped_for_the_filter_graph(self):
        self.assertEqual(encoder.filter_path("C:/Temp/a b/x.cube"), r"C\\:/Temp/a b/x.cube")

    def test_zscale_chain_runs_where_ffmpeg_has_it(self):
        import shutil
        import subprocess
        if not shutil.which("ffmpeg") or not encoder.ffmpeg_has_filter("zscale"):
            self.skipTest("ffmpeg without zscale")
        vf = encoder.scale_filter(360, 640, "bt2020", hdr_transfer="arib-std-b67")
        result = subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", _BT2020_SDR_SOURCE.format(d=0.2),
             "-vf", vf, "-f", "null", "-"],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


class HdrPictureTests(unittest.TestCase):
    """Real HLG and PQ pixels through the reframe scale without zscale.

    Each fixture is testsrc2 carried to BT.2020 display light with 203 nits
    as reference white, then encoded with the HLG or PQ curve. Converted
    back, it should look like testsrc2 rendered as plain SDR.
    """

    @classmethod
    def setUpClass(cls):
        import shutil
        import tempfile
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            raise unittest.SkipTest("ffmpeg/ffprobe not installed")
        try:
            import numpy  # noqa: F401
        except ImportError:
            raise unittest.SkipTest("numpy not installed")
        cls._dir = tempfile.TemporaryDirectory()
        cls.td = cls._dir.name
        cls._cache = mock.patch.dict(encoder.paths, {"cache": os.path.join(cls.td, "cache")})
        cls._cache.start()
        cls.sdr = os.path.join(cls.td, "sdr.mp4")
        cls._render(["-f", "lavfi", "-i", _SDR_SOURCE.format(d=1)], cls.sdr,
                    os.path.join(cls.td, "none.mp4"))
        cls.want = _picture(cls.sdr)

    @classmethod
    def tearDownClass(cls):
        cls._cache.stop()
        cls._dir.cleanup()

    @staticmethod
    def _render(src_args, out, path_for_probe):
        import subprocess
        from services import video_processor as vp
        with mock.patch.object(encoder, "ffmpeg_has_filter", return_value=False, create=True):
            vf = "crop=202:360:219:0," + vp._scale(360, 640, path_for_probe)
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", *src_args, "-vf", vf,
             "-c:v", "libx264", "-crf", "12", "-pix_fmt", "yuv420p", out],
            check=True, capture_output=True, timeout=120,
        )

    def _check(self, transfer):
        src = os.path.join(self.td, f"{transfer}.mp4")
        _write_hdr_fixture(transfer, src)
        self.assertEqual(_tags(src)["color_transfer"], transfer)
        out = os.path.join(self.td, f"{transfer}-out.mp4")
        self._render(["-i", src], out, src)
        self.assertEqual(
            _tags(out),
            {"color_space": "bt709", "color_transfer": "bt709", "color_primaries": "bt709"},
        )
        got = _picture(out)
        self.assertAlmostEqual(got["YAVG"], self.want["YAVG"], delta=self.want["YAVG"] * 0.03)
        self.assertAlmostEqual(got["SATAVG"], self.want["SATAVG"], delta=self.want["SATAVG"] * 0.05)

    def test_an_hlg_clip_renders_as_bt709_sdr(self):
        # Read through the SDR BT.2020 curve by colorspace, these frames came
        # out at luma 105.9 and saturation 49.8 against 125.8 and 55.5.
        self._check("arib-std-b67")

    def test_a_pq_clip_renders_as_bt709_sdr(self):
        # Through colorspace: luma 96.2 and saturation 25.7 against 125.8 and 55.5.
        self._check("smpte2084")

    def test_an_sdr_bt2020_clip_only_has_its_gamut_converted(self):
        src = os.path.join(self.td, "bt2020.mp4")
        import subprocess
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", _BT2020_SDR_SOURCE.format(d=1),
             "-c:v", "libx264", "-crf", "12", "-pix_fmt", "yuv420p10le", src],
            check=True, capture_output=True, timeout=120,
        )
        out = os.path.join(self.td, "bt2020-out.mp4")
        self._render(["-i", src], out, src)
        got = _picture(out)
        self.assertAlmostEqual(got["YAVG"], self.want["YAVG"], delta=self.want["YAVG"] * 0.03)
        self.assertAlmostEqual(got["SATAVG"], self.want["SATAVG"], delta=self.want["SATAVG"] * 0.05)


# testsrc2 at half saturation as SDR: the picture an SDR screen should show.
# Its bars at full saturation sit on the BT.709 gamut edge, where a 65 point
# LUT lifts the channels that should be 0: luma came out 5% high there.
_SDR_SOURCE = "testsrc2=s=640x360:r=10:d={d},hue=s=0.5,format=rgb24"
# The same pixels carried into BT.2020 with the SDR BT.2020 curve.
_BT2020_SDR_SOURCE = (
    _SDR_SOURCE + ",format=yuv420p10,"
    "setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv,"
    "colorspace=all=bt2020:iall=bt709"
)

_BT709_TO_2020 = (
    (0.627404, 0.329283, 0.043313),
    (0.069097, 0.919540, 0.011362),
    (0.016391, 0.088013, 0.895595),
)


def _write_hdr_fixture(transfer: str, path: str) -> None:
    """testsrc2 encoded as real HLG or PQ BT.2020 frames, built pixel by pixel."""
    import subprocess
    import numpy as np

    w, h, frames = 640, 360, 10
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", _SDR_SOURCE.format(d=1),
         "-f", "rawvideo", "-pix_fmt", "rgb48le", "-"],
        check=True, capture_output=True, timeout=120,
    ).stdout
    sdr = np.frombuffer(raw, dtype="<u2").reshape(frames, h, w, 3) / 65535.0
    # BT.1886 display light, reference white at 203 nits, into BT.2020 primaries.
    nits = (sdr ** 2.4) @ np.array(_BT709_TO_2020).T * 203.0
    if transfer == "arib-std-b67":
        # Inverse OOTF for a 1000 nit display (gamma 1.2), then the HLG OETF.
        yd = nits @ np.array([0.2627, 0.6780, 0.0593])
        scene = nits / 1000.0 * np.power(np.maximum(yd / 1000.0, 1e-9), (1 - 1.2) / 1.2)[..., None]
        a, b, c = 0.17883277, 0.28466892, 0.55991073
        signal = np.where(
            scene <= 1 / 12,
            np.sqrt(3 * scene),
            a * np.log(np.maximum(12 * scene - b, 1e-9)) + c,
        )
    else:
        m1, m2 = 2610 / 16384, 2523 / 4096 * 128
        c1, c2, c3 = 3424 / 4096, 2413 / 4096 * 32, 2392 / 4096 * 32
        y = np.power(nits / 10000.0, m1)
        signal = np.power((c1 + c2 * y) / (1 + c3 * y), m2)
    pixels = np.clip(np.round(signal * 65535), 0, 65535).astype("<u2").tobytes()
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb48le",
         "-s", f"{w}x{h}", "-r", "10", "-i", "-",
         "-vf", "scale=out_color_matrix=bt2020:out_range=tv,format=yuv420p10le,"
                f"setparams=color_primaries=bt2020:color_trc={transfer}:colorspace=bt2020nc:range=tv",
         "-c:v", "libx264", "-crf", "12", path],
        input=pixels, check=True, capture_output=True, timeout=120,
    )


def _tags(path):
    import subprocess
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=color_space,color_transfer,color_primaries", "-of", "json", path],
        capture_output=True, text=True, check=True,
    ).stdout
    return json.loads(out)["streams"][0]


def _picture(path):
    """Mean luma and saturation across the file, from signalstats."""
    import subprocess
    out = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", path, "-vf",
         "signalstats,metadata=print:file=-", "-f", "null", "-"],
        capture_output=True, text=True, check=True,
    ).stdout
    means = {}
    for key in ("YAVG", "SATAVG"):
        values = [float(line.split("=")[1]) for line in out.splitlines()
                  if line.startswith(f"lavfi.signalstats.{key}=")]
        means[key] = sum(values) / len(values)
    return means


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

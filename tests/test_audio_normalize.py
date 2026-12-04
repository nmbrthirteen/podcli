"""Tests for backend.services.audio_normalize.

Tests the pure helpers and the two-pass orchestration by mocking
proc_run so no actual ffmpeg process is spawned.
"""

import os
import re
import sys
import unittest
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BACKEND_ROOT = os.path.join(ROOT, "backend")
if BACKEND_ROOT not in sys.path:
    sys.path.insert(0, BACKEND_ROOT)

from services import audio_normalize as an


class ParseLoudnormStatsTests(unittest.TestCase):
    def test_empty_stderr_returns_none(self):
        self.assertIsNone(an._parse_loudnorm_stats(""))
        self.assertIsNone(an._parse_loudnorm_stats(None))  # type: ignore[arg-type]

    def test_missing_json_block_returns_none(self):
        self.assertIsNone(
            an._parse_loudnorm_stats("no json here at all, just text")
        )

    def test_parses_valid_json_block(self):
        stderr = (
            "some ffmpeg noise\n"
            '{"input_i": "-20.5", "input_tp": "-2.0", '
            '"input_lra": "5.5", "input_thresh": "-30.0", '
            '"target_offset": "-0.5"}\n'
            "more noise\n"
        )
        data = an._parse_loudnorm_stats(stderr)
        self.assertIsNotNone(data)
        self.assertEqual(data["input_i"], "-20.5")
        self.assertEqual(data["input_tp"], "-2.0")

    def test_rejects_negative_infinity_input(self):
        # -inf means silence / too-short clip; two-pass isn't meaningful
        stderr = '{"input_i": "-inf", "input_tp": "-inf"}'
        self.assertIsNone(an._parse_loudnorm_stats(stderr))

    def test_rejects_positive_infinity_input(self):
        stderr = '{"input_i": "inf", "input_tp": "0"}'
        self.assertIsNone(an._parse_loudnorm_stats(stderr))

    def test_rejects_empty_input_i(self):
        stderr = '{"input_i": "", "input_tp": "0"}'
        self.assertIsNone(an._parse_loudnorm_stats(stderr))

    def test_rejects_malformed_json(self):
        stderr = '{"input_i": "-20", '  # truncated
        self.assertIsNone(an._parse_loudnorm_stats(stderr))


def _ebur128_summary(dbtp: float) -> str:
    return (
        "[Parsed_ebur128_0 @ 0x1] t: 0.1 TPK: -33.8 dBFS\n"
        "[Parsed_ebur128_0 @ 0x1] Summary:\n\n"
        "  Integrated loudness:\n    I:         -14.2 LUFS\n\n"
        "  True peak:\n"
        f"    Peak:       {dbtp:.1f} dBFS\n"
    )


class TruePeakTests(unittest.TestCase):
    def test_parses_the_summary_peak_not_a_running_value(self):
        self.assertEqual(an._parse_true_peak(_ebur128_summary(-0.3)), -0.3)

    def test_unparseable_is_none(self):
        self.assertIsNone(an._parse_true_peak(""))
        self.assertIsNone(an._parse_true_peak("no summary"))

    def test_silence_reads_as_minus_infinity(self):
        silent = an._parse_true_peak(_ebur128_summary(-1.0).replace("-1.0", "-inf"))
        self.assertEqual(silent, float("-inf"))
        self.assertEqual(an.peak_trim_db(silent), 0.0)

    def test_trim_lands_under_the_ceiling(self):
        # The Creativity clip measured -0.3 dBTP after the encode.
        trim = an.peak_trim_db(-0.3)
        self.assertLess(trim, 0)
        self.assertLessEqual(-0.3 + trim, an.TRUE_PEAK_CEILING)

    def test_no_trim_at_or_under_the_ceiling(self):
        self.assertEqual(an.peak_trim_db(-1.0), 0.0)
        self.assertEqual(an.peak_trim_db(-3.2), 0.0)


class NormalizeAudioTests(unittest.TestCase):
    def _ok(self, stderr: str = "") -> mock.Mock:
        return mock.Mock(returncode=0, stdout="", stderr=stderr)

    def _peak(self, dbtp: float) -> mock.Mock:
        return self._ok(stderr=_ebur128_summary(dbtp))

    def test_two_pass_when_loudnorm_stats_available(self):
        measure_stderr = (
            '{"input_i": "-20.5", "input_tp": "-2.0", '
            '"input_lra": "5.5", "input_thresh": "-30.0", '
            '"target_offset": "-0.5"}'
        )
        with mock.patch.object(
            an, "proc_run",
            side_effect=[self._ok(stderr=measure_stderr), self._ok(), self._peak(-2.1)],
        ) as mocked:
            result = an.normalize_audio("/in.mp4", "/out.mp4")
            self.assertEqual(result, "/out.mp4")
            self.assertEqual(mocked.call_count, 3)
            # Second call (apply) should include the measured values
            apply_cmd = mocked.call_args_list[1].args[0]
            joined = " ".join(apply_cmd)
            self.assertIn("measured_I=-20.5", joined)
            self.assertIn("linear=true", joined)

    def test_single_pass_fallback_on_missing_stats(self):
        with mock.patch.object(
            an, "proc_run",
            side_effect=[self._ok(stderr="no stats here"), self._ok(), self._peak(-2.1)],
        ) as mocked:
            result = an.normalize_audio("/in.mp4", "/out.mp4")
            self.assertEqual(result, "/out.mp4")
            apply_cmd = mocked.call_args_list[1].args[0]
            joined = " ".join(apply_cmd)
            # No measured_* values: single-pass filter
            self.assertNotIn("measured_I", joined)
            self.assertIn("loudnorm=I=-14.0", joined)

    def test_single_pass_fallback_on_inf_measurement(self):
        measure_stderr = '{"input_i": "-inf"}'
        with mock.patch.object(
            an, "proc_run",
            side_effect=[self._ok(stderr=measure_stderr), self._ok(), self._peak(-2.1)],
        ) as mocked:
            result = an.normalize_audio("/in.mp4", "/out.mp4")
            apply_cmd = mocked.call_args_list[1].args[0]
            joined = " ".join(apply_cmd)
            self.assertNotIn("measured_I", joined)

    def test_custom_target_lufs(self):
        with mock.patch.object(
            an, "proc_run",
            side_effect=[self._ok(stderr=""), self._ok(), self._peak(-2.1)],
        ) as mocked:
            an.normalize_audio("/in.mp4", "/out.mp4", target_lufs=-16.0)
            apply_cmd = mocked.call_args_list[1].args[0]
            joined = " ".join(apply_cmd)
            self.assertIn("loudnorm=I=-16.0", joined)

    def test_loudnorm_aims_under_the_ceiling(self):
        with mock.patch.object(
            an, "proc_run",
            side_effect=[self._ok(stderr=""), self._ok(), self._peak(-2.1)],
        ) as mocked:
            an.normalize_audio("/in.mp4", "/out.mp4")
            joined = " ".join(mocked.call_args_list[1].args[0])
            self.assertIn(f"TP={an._LOUDNORM_TP}", joined)
            self.assertLess(an._LOUDNORM_TP, an.TRUE_PEAK_CEILING)

    def test_loudnorm_targets_the_same_peak_as_main(self):
        # Aimed at -2, two-pass dynamic mode still encoded to -0.2 dBTP, and
        # the trim then left the clip at -15.3 LUFS where -1.5 gave -14.1.
        self.assertEqual(an._LOUDNORM_TP, -1.5)

    def test_trim_loop_holds_the_ceiling_after_an_overshooting_encode(self):
        """Stub encode: the AAC pass lands 1.3 dB over what loudnorm aimed at."""
        peaks = []

        def run(cmd, **_kw):
            if "ebur128=peak=true" in cmd:
                af = encodes[-1][encodes[-1].index("-af") + 1]
                match = re.search(r"volume=(-?\d+(?:\.\d+)?)dB", af)
                peaks.append(an._LOUDNORM_TP + 1.3 + (float(match.group(1)) if match else 0.0))
                return self._peak(peaks[-1])
            if "-c:v" in cmd:
                encodes.append(cmd)
            return self._ok()

        encodes = []
        with mock.patch.object(an, "proc_run", side_effect=run):
            an.normalize_audio("/in.mp4", "/out.mp4")
        self.assertGreater(peaks[0], an.TRUE_PEAK_CEILING)
        self.assertLessEqual(peaks[-1], an.TRUE_PEAK_CEILING)
        self.assertLessEqual(len(encodes), an._MAX_TRIMS + 1)

    def test_encode_overshoot_is_trimmed_and_redone(self):
        with mock.patch.object(
            an, "proc_run",
            side_effect=[
                self._ok(stderr=""),
                self._ok(), self._peak(-0.3),
                self._ok(), self._peak(-1.4),
            ],
        ) as mocked:
            an.normalize_audio("/in.mp4", "/out.mp4")
            self.assertEqual(mocked.call_count, 5)
            first = " ".join(mocked.call_args_list[1].args[0])
            redo = " ".join(mocked.call_args_list[3].args[0])
            self.assertNotIn("volume=", first)
            self.assertIn(f"volume={an.peak_trim_db(-0.3):.2f}dB", redo)
            # Picture is never re-encoded by the loudness step.
            self.assertIn("-c:v copy", redo)

    def _volumes(self, mocked) -> list:
        """The volume= trim of every encode, 0.0 for an encode without one."""
        trims = []
        for call in mocked.call_args_list:
            cmd = call.args[0]
            if "-c:v" not in cmd:
                continue
            match = re.search(r"volume=(-?\d+(?:\.\d+)?)dB", cmd[cmd.index("-af") + 1])
            trims.append(float(match.group(1)) if match else 0.0)
        return trims

    def test_trims_stop_after_the_cap_and_a_final_trim_holds_the_ceiling(self):
        effects = [self._ok(stderr="")]
        for _ in range(an._MAX_TRIMS + 1):
            effects += [self._ok(), self._peak(0.5)]
        effects += [self._ok(), self._peak(-1.4)]
        with mock.patch.object(an, "proc_run", side_effect=effects) as mocked:
            an.normalize_audio("/in.mp4", "/out.mp4")
        # The final trim is encoded, then measured once more.
        self.assertEqual(mocked.call_count, 1 + 2 * (an._MAX_TRIMS + 1) + 2)
        trims = self._volumes(mocked)
        self.assertEqual(len(trims), an._MAX_TRIMS + 2)
        step = an.peak_trim_db(0.5)
        # Gain is linear, so the last reading plus the extra margin lands under.
        self.assertAlmostEqual(trims[-1] - trims[-2], step - an._FINAL_MARGIN, places=2)
        self.assertLessEqual(0.5 + trims[-1] - trims[-2], an.TRUE_PEAK_CEILING - an._FINAL_MARGIN)

    def test_a_final_peak_still_over_the_ceiling_is_reported(self):
        effects = [self._ok(stderr="")]
        for _ in range(an._MAX_TRIMS + 1):
            effects += [self._ok(), self._peak(0.5)]
        effects += [self._ok(), self._peak(-0.6)]
        with (
            mock.patch.object(an, "proc_run", side_effect=effects),
            mock.patch.object(an, "log_warn") as warned,
        ):
            self.assertEqual(an.normalize_audio("/in.mp4", "/out.mp4"), "/out.mp4")
        self.assertIn("over the -1 dBTP ceiling", warned.call_args.args[1])

    def test_a_failed_measurement_is_not_a_pass(self):
        failed = mock.Mock(returncode=1, stdout="", stderr="decode error")
        with mock.patch.object(
            an, "proc_run",
            side_effect=[self._ok(stderr=""), self._ok(), failed, self._ok(), self._peak(-3.0)],
        ) as mocked:
            self.assertEqual(an.normalize_audio("/in.mp4", "/out.mp4"), "/out.mp4")
        self.assertEqual(self._volumes(mocked), [0.0, an._UNMEASURED_TRIM])

    def test_a_silent_clip_passes_on_the_first_encode(self):
        silent = self._ok(stderr=_ebur128_summary(-1.0).replace("-1.0", "-inf"))
        with mock.patch.object(
            an, "proc_run", side_effect=[self._ok(stderr=""), self._ok(), silent],
        ) as mocked:
            an.normalize_audio("/in.mp4", "/out.mp4")
        self.assertEqual(mocked.call_count, 3)

    def test_raises_on_apply_failure(self):
        fail = mock.Mock(returncode=1, stdout="", stderr="broken")
        with mock.patch.object(
            an, "proc_run",
            side_effect=[self._ok(stderr=""), fail],
        ):
            with self.assertRaises(RuntimeError):
                an.normalize_audio("/in.mp4", "/out.mp4")


class ReExportTests(unittest.TestCase):
    def test_video_processor_still_exposes_normalize_audio(self):
        from services import video_processor as vp
        self.assertIs(vp.normalize_audio, an.normalize_audio)


if __name__ == "__main__":
    unittest.main()

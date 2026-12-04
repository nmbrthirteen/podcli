"""Tests for backend.services.hdr_lut: the HLG and PQ to BT.709 LUT maths."""

import math
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BACKEND_ROOT = os.path.join(ROOT, "backend")
if BACKEND_ROOT not in sys.path:
    sys.path.insert(0, BACKEND_ROOT)

from services import hdr_lut

HLG, PQ = "arib-std-b67", "smpte2084"
# PQ signal for 203 nits, BT.2408 reference white.
PQ_REFERENCE = 0.5806888810416109


class ConvertTests(unittest.TestCase):
    def test_reference_white_lands_just_under_sdr_white(self):
        for transfer, signal in ((HLG, 0.75), (PQ, PQ_REFERENCE)):
            out = hdr_lut.convert(transfer, (signal,) * 3)
            for c in out:
                self.assertAlmostEqual(c, out[0], places=4)
            # The knee takes the top 10% of display light, so white keeps ~98%.
            self.assertGreater(out[0], 0.97)
            self.assertLess(out[0], 1.0)

    def test_black_stays_black_and_peaks_reach_white(self):
        for transfer in (HLG, PQ):
            self.assertEqual(hdr_lut.convert(transfer, (0.0, 0.0, 0.0)), (0.0, 0.0, 0.0))
            for c in hdr_lut.convert(transfer, (1.0, 1.0, 1.0)):
                self.assertAlmostEqual(c, 1.0, places=4)

    def test_a_grey_ramp_only_gets_brighter(self):
        for transfer in (HLG, PQ):
            ramp = [hdr_lut.convert(transfer, (v / 64,) * 3)[0] for v in range(65)]
            self.assertEqual(ramp, sorted(ramp))

    def test_mid_grey_keeps_its_sdr_level(self):
        # SDR 50% grey shown at 203 nits reference white, as HLG.
        nits = 0.5 ** 2.4 * 203.0
        scene = (nits / 1000.0) * (nits / 1000.0) ** ((1 - 1.2) / 1.2)
        a, b, c = 0.17883277, 0.28466892, 0.55991073
        signal = (3 * scene) ** 0.5 if scene <= 1 / 12 else a * math.log(12 * scene - b) + c
        self.assertAlmostEqual(hdr_lut.convert(HLG, (signal,) * 3)[0], 0.5, places=3)

    def test_bt2020_primaries_land_inside_bt709(self):
        for transfer in (HLG, PQ):
            for primary in ((0.75, 0, 0), (0, 0.75, 0), (0, 0, 0.75), (1, 0, 0), (0, 1, 0)):
                out = hdr_lut.convert(transfer, primary)
                for c in out:
                    self.assertGreaterEqual(c, 0.0)
                    self.assertLessEqual(c, 1.0)

    def test_a_bt709_colour_keeps_its_zero_channels(self):
        # Pure SDR red carried into BT.2020 at reference white.
        rgb2020 = (0.627404, 0.069097, 0.016391)
        nits = [c * 203.0 for c in rgb2020]
        m1, m2 = 2610 / 16384, 2523 / 4096 * 128
        c1, c2, c3 = 3424 / 4096, 2413 / 4096 * 32, 2392 / 4096 * 32
        signal = tuple(((c1 + c2 * (n / 1e4) ** m1) / (1 + c3 * (n / 1e4) ** m1)) ** m2 for n in nits)
        r, g, b = hdr_lut.convert(PQ, signal)
        self.assertGreater(r, 0.97)
        self.assertLess(g, 0.02)
        self.assertLess(b, 0.02)


class CubeFileTests(unittest.TestCase):
    def test_cube_header_and_size(self):
        text = hdr_lut.cube_text(HLG, size=3)
        lines = text.splitlines()
        self.assertIn("LUT_3D_SIZE 3", lines)
        self.assertEqual(len([l for l in lines if l[0].isdigit()]), 27)
        # Red changes fastest: the second entry is r=0.5, the fourth g=0.5.
        entry = lambda rgb: " ".join(f"{c:.6f}" for c in hdr_lut.convert(HLG, rgb))
        self.assertEqual(lines[4], "0.000000 0.000000 0.000000")
        self.assertEqual(lines[5], entry((0.5, 0.0, 0.0)))
        self.assertEqual(lines[7], entry((0.0, 0.5, 0.0)))

    def test_cube_is_written_once_into_the_cache(self):
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(hdr_lut, "cube_text", return_value="LUT_3D_SIZE 2\n") as make:
            path = hdr_lut.cube_path(PQ, td)
            self.assertTrue(path.startswith(os.path.join(td, "color")))
            self.assertEqual(hdr_lut.cube_path(PQ, td), path)
            self.assertEqual(make.call_count, 1)
            self.assertEqual(os.listdir(os.path.dirname(path)), [os.path.basename(path)])

    def test_only_hlg_and_pq_have_a_lut(self):
        self.assertTrue(hdr_lut.supports(HLG))
        self.assertTrue(hdr_lut.supports(PQ))
        self.assertFalse(hdr_lut.supports("bt2020-10"))


if __name__ == "__main__":
    unittest.main()

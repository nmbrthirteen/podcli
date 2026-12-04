"""3D LUTs that convert HLG and PQ BT.2020 frames to BT.709 SDR.

The bundled ffmpeg has no zscale, and colorspace cannot decode HLG or PQ:
it reads them through the SDR BT.2020 curve. lut3d is native to every
build, so the conversion is baked into a .cube file instead.

Each LUT maps non-linear BT.2020 R'G'B' to non-linear BT.709 R'G'B':
decode the transfer to display light with 203 nits as SDR reference white,
compress the highlights above a knee, convert the gamut and clip what falls
outside BT.709, and encode with the BT.709 display gamma 2.4.
"""

from __future__ import annotations

import math
import os
import tempfile

LUT_SIZE = 65
# Bump when the maths changes, so cached files from older builds are not reused.
_VERSION = 2

# BT.2408 reference white: HLG 75% and PQ 58% both display 203 nits, which
# lands on SDR 100%.
_REFERENCE_NITS = 203.0
_HLG_PEAK_NITS = 1000.0
_HLG_GAMMA = 1.2

# Display light under the knee passes through untouched, so SDR-range content
# keeps its levels. Above it the highlights roll off towards 1.0.
_KNEE = 0.9

_HLG_A, _HLG_B, _HLG_C = 0.17883277, 0.28466892, 0.55991073
_PQ_M1, _PQ_M2 = 2610 / 16384, 2523 / 4096 * 128
_PQ_C1, _PQ_C2, _PQ_C3 = 3424 / 4096, 2413 / 4096 * 32, 2392 / 4096 * 32

_BT2020_LUMA = (0.2627, 0.6780, 0.0593)
_BT709_LUMA = (0.2126, 0.7152, 0.0722)
# BT.2087 linear-light BT.2020 to BT.709.
_BT2020_TO_709 = (
    (1.660491, -0.587641, -0.072850),
    (-0.124550, 1.132900, -0.008349),
    (-0.018151, -0.100579, 1.118730),
)


def _hlg_inverse_oetf(v: float) -> float:
    if v <= 0.5:
        return v * v / 3.0
    return (math.exp((v - _HLG_C) / _HLG_A) + _HLG_B) / 12.0


def _pq_eotf_nits(v: float) -> float:
    p = v ** (1.0 / _PQ_M2)
    return 10000.0 * (max(p - _PQ_C1, 0.0) / (_PQ_C2 - _PQ_C3 * p)) ** (1.0 / _PQ_M1)


# HLG scene light at reference white, raised by the system gamma.
_HLG_REFERENCE = _hlg_inverse_oetf(0.75) ** _HLG_GAMMA


def _hlg_display(rgb: tuple) -> tuple:
    """HLG signal to display light, 1.0 at reference white (OOTF, gamma 1.2)."""
    scene = [_hlg_inverse_oetf(c) for c in rgb]
    ys = sum(k * c for k, c in zip(_BT2020_LUMA, scene))
    gain = ys ** (_HLG_GAMMA - 1.0) / _HLG_REFERENCE if ys > 0 else 0.0
    return tuple(c * gain for c in scene)


def _pq_display(rgb: tuple) -> tuple:
    """PQ signal to display light, 1.0 at 203 nits."""
    return tuple(_pq_eotf_nits(c) / _REFERENCE_NITS for c in rgb)


def _shoulder(x: float, peak: float) -> float:
    """Identity up to the knee, then a curve that meets 1.0 at `peak`.

    Extended Reinhard on the part above the knee, with slope 1 at the knee
    so mid-tones and highlights join without a visible band.
    """
    if x <= _KNEE:
        return x
    room = 1.0 - _KNEE
    y = (x - _KNEE) / room
    white = max((peak - _KNEE) / room, 1.0)
    return _KNEE + room * min(y * (1.0 + y / (white * white)) / (1.0 + y), 1.0)


def _tone_map(rgb: tuple, peak: float) -> tuple:
    """Roll off the brightest channel and scale the others with it, so hue holds."""
    top = max(rgb)
    if top <= _KNEE:
        return rgb
    scale = _shoulder(top, peak) / top
    return tuple(c * scale for c in rgb)


def _to_bt709(rgb: tuple) -> tuple:
    """BT.2020 display light to BT.709, clipped into the BT.709 gamut.

    A colour BT.709 holds passes through exactly. One outside it is
    desaturated towards its own luminance until no channel is below 0 or
    above 1, which keeps its hue and brightness. A compression knee inside
    the gamut was tried first: the gamma encode magnified it, and pure SDR
    red came back with its green channel at 22%.
    """
    out = [sum(m * c for m, c in zip(row, rgb)) for row in _BT2020_TO_709]
    low, high = min(out), max(out)
    if low < 0.0 or high > 1.0:
        y = min(max(sum(k * c for k, c in zip(_BT709_LUMA, out)), 0.0), 1.0)
        keep = 1.0
        if low < 0.0:
            keep = min(keep, y / (y - low))
        if high > 1.0:
            keep = min(keep, (1.0 - y) / (high - y))
        out = [y + (c - y) * keep for c in out]
    return tuple(min(max(c, 0.0), 1.0) for c in out)


_DECODERS = {
    "arib-std-b67": (_hlg_display, _HLG_PEAK_NITS / _REFERENCE_NITS),
    "smpte2084": (_pq_display, 10000.0 / _REFERENCE_NITS),
}


def convert(transfer: str, rgb: tuple) -> tuple:
    """One BT.2020 R'G'B' triplet, 0-1, to BT.709 SDR R'G'B'."""
    decode, peak = _DECODERS[transfer]
    linear = _to_bt709(_tone_map(decode(rgb), peak))
    return tuple(c ** (1.0 / 2.4) for c in linear)


def supports(transfer: str) -> bool:
    """Whether a LUT exists for this transfer."""
    return transfer in _DECODERS


def cube_text(transfer: str, size: int = LUT_SIZE) -> str:
    """The LUT as .cube text, red changing fastest."""
    axis = [i / (size - 1) for i in range(size)]
    lines = [
        f'TITLE "{transfer} BT.2020 to BT.709 SDR"',
        f"LUT_3D_SIZE {size}",
        "DOMAIN_MIN 0.0 0.0 0.0",
        "DOMAIN_MAX 1.0 1.0 1.0",
    ]
    for b in axis:
        for g in axis:
            for r in axis:
                out = convert(transfer, (r, g, b))
                lines.append(f"{out[0]:.6f} {out[1]:.6f} {out[2]:.6f}")
    return "\n".join(lines) + "\n"


def cube_path(transfer: str, cache_dir: str) -> str:
    """The cached .cube for this transfer, written on first use."""
    path = os.path.join(cache_dir, "color", f"{transfer}-to-bt709-v{_VERSION}-{LUT_SIZE}.cube")
    if os.path.exists(path):
        return path
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # Renders run in parallel, so each writes its own file and renames it in.
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".cube.tmp")
    try:
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            handle.write(cube_text(transfer))
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return path

"""Two-pass audio loudness normalization via ffmpeg loudnorm filter.

Extracted from video_processor.py. Takes a rendered clip and brings
its audio to the target LUFS (−14 by default, which is the TikTok /
YouTube Shorts standard).
"""

from __future__ import annotations

import json
import re

from services.media_probe import ffmpeg_timeout, get_media_duration_seconds
from utils.log import warn as log_warn
from utils.proc import run as proc_run


# The delivered file's true peak never goes above this. loudnorm's limiter
# runs before the resample to 44.1k and the AAC encode, and both overshoot:
# a clip aimed at -1.5 measured -0.3 dBTP once encoded. The trim loop below
# owns the ceiling. Aiming loudnorm lower instead backfired: aimed at -2, a
# clip still encoded to -0.2 dBTP, and after its trim it sat at -15.3 LUFS
# where -1.5 had delivered -14.1.
TRUE_PEAK_CEILING = -1.0
_LOUDNORM_TP = -1.5
# Trims land this far under the ceiling, so one retry is normally enough.
_TRIM_MARGIN = 0.2
_MAX_TRIMS = 2
# Nothing measures the last trim, so it lands this much further under. Gain
# is linear, so the last reading sizes it. A limiter cannot do this job: the
# AAC encode overshoots after it, and a hot clip limited to -2.5 dBFS still
# encoded to +0.2 dBTP.
_FINAL_MARGIN = 1.0
# With no reading the overshoot is unknown, so the trim covers the worst seen:
# loudnorm aimed at -2 once encoded to -0.2 dBTP.
_UNMEASURED_TRIM = -3.0


def normalize_audio(
    input_path: str,
    output_path: str,
    target_lufs: float = -14.0,
) -> str:
    """Normalize audio to target LUFS with the true peak at or under -1 dBTP.

    Uses a two-pass loudnorm filter when possible: first pass measures
    the clip's loudness stats, second pass applies linear correction.
    Falls back to a single-pass loudnorm when measurement is missing
    or returns −inf (silent / very short clips).

    The encoded result is then measured, and if the encode pushed the true
    peak over the ceiling the audio is redone with the gain trimmed by the
    overshoot. An output still over after the last trim, or one that could
    not be measured, gets one final unmeasured trim with extra room. The
    picture is stream-copied every time.
    """
    timeout = ffmpeg_timeout(get_media_duration_seconds(input_path))

    # First pass: measure current loudness.
    measure_cmd = [
        "ffmpeg", "-y",
        "-i", input_path,
        "-af", f"loudnorm=I={target_lufs}:TP={_LOUDNORM_TP}:LRA=11:print_format=json",
        "-f", "null", "-",
    ]
    result = proc_run(measure_cmd, timeout=timeout, check=False)

    loudnorm_data = _parse_loudnorm_stats(result.stderr)

    if loudnorm_data:
        # Second pass: apply measured correction.
        af_filter = (
            f"loudnorm=I={target_lufs}:TP={_LOUDNORM_TP}:LRA=11:"
            f"measured_I={loudnorm_data.get('input_i', '-24')}:"
            f"measured_TP={loudnorm_data.get('input_tp', '-1')}:"
            f"measured_LRA={loudnorm_data.get('input_lra', '7')}:"
            f"measured_thresh={loudnorm_data.get('input_thresh', '-34')}:"
            f"offset={loudnorm_data.get('target_offset', '0')}:"
            f"linear=true"
        )
    else:
        # Single-pass fallback.
        af_filter = f"loudnorm=I={target_lufs}:TP={_LOUDNORM_TP}:LRA=11"

    def encode(trim_db: float) -> None:
        af = f"{af_filter},volume={trim_db:.2f}dB" if trim_db else af_filter
        cmd = [
            "ffmpeg", "-y",
            "-i", input_path,
            "-af", af,
            "-c:v", "copy",
            "-c:a", "aac",
            "-b:a", "192k",
            "-ar", "44100",
            "-movflags", "+faststart",
            output_path,
        ]
        result = proc_run(cmd, timeout=timeout, check=False)
        if result.returncode != 0:
            raise RuntimeError(f"FFmpeg normalize failed: {result.stderr[-500:]}")

    trim_db = 0.0
    for _ in range(_MAX_TRIMS + 1):
        encode(trim_db)
        peak = measure_true_peak(output_path, timeout)
        if peak is None:
            encode(trim_db + _UNMEASURED_TRIM)
            _check_final_peak(output_path, timeout)
            return output_path
        step = peak_trim_db(peak)
        if step == 0.0:
            return output_path
        trim_db += step
    encode(trim_db - _FINAL_MARGIN)
    _check_final_peak(output_path, timeout)
    return output_path


def _check_final_peak(path: str, timeout: float) -> None:
    """Measure the last encode and say so when it can't be shown under the ceiling.

    The clip still ships: a peak a fraction over the ceiling beats no clip.
    """
    peak = measure_true_peak(path, timeout)
    if peak is None:
        log_warn("audio", "couldn't measure the true peak after the final trim", path=path)
    elif peak > TRUE_PEAK_CEILING:
        log_warn("audio", f"true peak {peak:.1f} dBTP is over the {TRUE_PEAK_CEILING:.0f} dBTP ceiling", path=path)


def peak_trim_db(true_peak: float, ceiling: float = TRUE_PEAK_CEILING) -> float:
    """Gain change, in dB, that brings a measured true peak under the ceiling.

    0.0 when it is already under, silence included.
    """
    if true_peak <= ceiling:
        return 0.0
    return round(ceiling - true_peak - _TRIM_MARGIN, 2)


def measure_true_peak(path: str, timeout: float) -> float | None:
    """The file's audio true peak in dBTP, from ebur128.

    -inf for a silent track, None when the measurement failed.
    """
    cmd = [
        "ffmpeg", "-nostats", "-i", path,
        "-map", "0:a:0", "-af", "ebur128=peak=true", "-f", "null", "-",
    ]
    result = proc_run(cmd, timeout=timeout, check=False)
    if result.returncode != 0:
        return None
    return _parse_true_peak(result.stderr)


def _parse_true_peak(stderr: str | None) -> float | None:
    """The true-peak value from ebur128's closing summary."""
    if not stderr:
        return None
    summary = stderr[stderr.rfind("Summary:"):] if "Summary:" in stderr else ""
    block = summary[summary.find("True peak:"):] if "True peak:" in summary else ""
    match = re.search(r"Peak:\s*(-?(?:\d+(?:\.\d+)?|inf))\s*dBFS", block)
    if not match:
        return None
    value = match.group(1)
    return float("-inf") if value.endswith("inf") else float(value)


def _parse_loudnorm_stats(stderr: str) -> dict | None:
    """Extract the loudnorm JSON block from ffmpeg stderr.

    Returns None if the block is missing, unparseable, or contains
    -inf input_i (which signals silence / a too-short clip where the
    two-pass correction isn't meaningful).
    """
    if not stderr:
        return None
    try:
        json_start = stderr.rfind("{")
        json_end = stderr.rfind("}") + 1
        if json_start < 0 or json_end <= json_start:
            return None
        data = json.loads(stderr[json_start:json_end])
    except (json.JSONDecodeError, ValueError):
        return None

    measured_i = str(data.get("input_i", ""))
    if "inf" in measured_i.lower() or measured_i == "":
        return None
    return data

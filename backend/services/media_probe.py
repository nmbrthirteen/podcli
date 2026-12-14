"""FFmpeg / ffprobe utility helpers.

Extracted from video_processor.py so small probing functions can be
reused (and unit-tested) without pulling in the 3600+ lines of the
rendering pipeline. The rendering module re-exports these to keep the
historical import surface stable.

All functions here route subprocess calls through utils.proc.run so
they inherit the mandatory timeout + structured logging.
"""

from __future__ import annotations

import functools
import json
import math
import os
from utils.log import warn as log_warn
import sys
from typing import Optional

from services.encoder import (
    DELIVERY_BUFSIZE,
    DELIVERY_MAXRATE,
    get_video_encode_flags,
    intermediate_video_flags,
    intermediate_x264_flags,
)
from utils.proc import has_flag_fallback, run as proc_run

# Max time for a short probe. Encode timeouts scale with duration via
# ffmpeg_timeout(); a 40s 1080x1920 libx264 slower pass on CPU can exceed 300s.
FFMPEG_TIMEOUT = 300

# Quality presets: name → (crf, preset) for libx264.
# Lower CRF = higher quality = larger file. 18 is visually lossless.
QUALITY_PRESETS = {
    "low":    {"crf": "28", "preset": "fast"},       # ~2-4 MB/min, fast encode
    "medium": {"crf": "23", "preset": "medium"},     # ~4-8 MB/min, balanced
    "high":   {"crf": "18", "preset": "slow"},       # ~8-15 MB/min, great quality
    "max":    {"crf": "14", "preset": "slower"},     # ~15-30 MB/min, near-lossless
}


def cpu_flags() -> list:
    """libx264 delivery flags for the current PODCLI_QUALITY. Read at call
    time so a `process --quality` set after import is what actually encodes."""
    quality = os.environ.get("PODCLI_QUALITY", "high")
    qp = QUALITY_PRESETS.get(quality, QUALITY_PRESETS["high"])
    return [
        "-c:v", "libx264",
        "-crf", qp["crf"],
        "-preset", qp["preset"],
        "-maxrate", DELIVERY_MAXRATE, "-bufsize", DELIVERY_BUFSIZE,
        "-profile:v", "high",
        "-pix_fmt", "yuv420p",
    ]


CPU_FLAGS = cpu_flags()


def ffmpeg_timeout(duration_s: float | None = None) -> float:
    """Seconds allowed for one encode. Probes keep using FFMPEG_TIMEOUT."""
    base = float(FFMPEG_TIMEOUT)
    if duration_s and duration_s > 0:
        ceiling = max(1800.0, min(7200.0, duration_s * 4.0))
        return min(ceiling, max(base, duration_s * 20.0 + 120.0))
    return base


REMOTION_TIMEOUT = 2 * 50 * 60 + 300


def remotion_timeout(duration_s: float | None = None) -> float:
    base = float(REMOTION_TIMEOUT)
    if duration_s and duration_s > 0:
        return max(base, duration_s * 12.0 + 900.0)
    return base


def _encode_duration(cmd_parts: list) -> float | None:
    for i, part in enumerate(cmd_parts[:-1]):
        if part == "-t":
            try:
                seconds = float(cmd_parts[i + 1])
            except (TypeError, ValueError):
                break
            if seconds > 0:
                return seconds
    for i, part in enumerate(cmd_parts[:-1]):
        if part == "-i":
            seconds = get_media_duration_seconds(str(cmd_parts[i + 1]))
            return seconds if seconds > 0 else None
    return None


def run_ffmpeg_with_fallback(
    cmd_parts_before_enc: list,
    cmd_parts_after_enc: list,
    output_path: str,
    label: str = "encode",
    duration_s: float | None = None,
    intermediate: bool = False,
) -> str:
    """Run an FFmpeg command with the best encoder; retry libx264 on failure.

    Final command shape:
        cmd_parts_before_enc + <encoder_flags> + cmd_parts_after_enc + [output_path]

    If the preferred hardware encoder fails, the function automatically
    retries with libx264 before raising.

    intermediate: a later step re-encodes this file, so encode it near
    lossless instead of at delivery quality.
    """
    if intermediate:
        enc_flags = intermediate_video_flags()
        fallback_flags = intermediate_x264_flags()
    else:
        enc_flags = get_video_encode_flags()
        fallback_flags = cpu_flags()
    cmd = cmd_parts_before_enc + enc_flags + cmd_parts_after_enc + [output_path]
    if duration_s is None:
        duration_s = _encode_duration(cmd_parts_before_enc)
    timeout = ffmpeg_timeout(duration_s)

    result = proc_run(cmd, timeout=timeout, check=False)
    if result.returncode == 0:
        return output_path

    # proc_run already reran a registered NVENC block on libx264; don't repeat it.
    if enc_flags != fallback_flags and not has_flag_fallback(cmd):
        print(
            f"Warning: HW encoder failed for {label}, falling back to libx264",
            file=sys.stderr,
        )
        cmd_fallback = cmd_parts_before_enc + fallback_flags + cmd_parts_after_enc + [output_path]
        result2 = proc_run(cmd_fallback, timeout=timeout, check=False)
        if result2.returncode == 0:
            return output_path
        raise RuntimeError(
            f"FFmpeg {label} failed (both HW and CPU): {result2.stderr[-500:]}"
        )

    raise RuntimeError(f"FFmpeg {label} failed: {result.stderr[-500:]}")


# ffprobe's color_space names mapped to the scale filter's in_color_matrix.
_SCALE_MATRIX = {
    "bt709": "bt709",
    "smpte170m": "bt601",
    "bt470bg": "bt601",
    "fcc": "fcc",
    "smpte240m": "smpte240m",
    "bt2020nc": "bt2020",
    "bt2020c": "bt2020",
}


def color_matrix_for(color_space: Optional[str], height: int) -> str:
    """The YUV matrix a stream was encoded with, as the scale filter names it.

    An untagged stream gets what players assume for its size: 601 below
    720 lines, 709 from there up. The scaler's own default for untagged
    input is 601 at any size, which would shift every untagged HD source.
    """
    matrix = _SCALE_MATRIX.get((color_space or "").lower())
    if matrix:
        return matrix
    return "bt601" if 0 < height < 720 else "bt709"


def hdr_transfer_for(transfer: Optional[str], primaries: Optional[str]) -> Optional[str]:
    """The transfer to tone-map from, or None when the stream is BT.709-class SDR.

    HLG and PQ are HDR. BT.2020 primaries under an SDR transfer still need
    the gamut converted, so they count too, read through the 2020 curve.
    """
    trc = (transfer or "").lower()
    if trc in ("arib-std-b67", "smpte2084"):
        return trc
    if (primaries or "").lower() == "bt2020":
        return "bt2020-10"
    return None


@functools.lru_cache(maxsize=64)
def _source_color(path: str) -> dict:
    cmd = [
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=color_space,color_transfer,color_primaries,color_range,height",
        "-of", "json", path,
    ]
    try:
        result = proc_run(cmd, timeout=FFMPEG_TIMEOUT, check=False)
        return (json.loads(result.stdout or "{}").get("streams") or [{}])[0]
    except Exception:
        return {}


def source_color_matrix(path: str) -> str:
    """The input matrix to convert from when scaling this file."""
    stream = _source_color(path)
    return color_matrix_for(stream.get("color_space"), int(stream.get("height") or 0))


def source_color_range(path: str) -> str:
    """pc for a full-range file, tv for limited range or untagged."""
    return "pc" if (_source_color(path).get("color_range") or "").lower() in ("pc", "jpeg") else "tv"


def source_hdr_transfer(path: str) -> Optional[str]:
    """The HDR transfer this file needs tone-mapping from, or None for SDR."""
    stream = _source_color(path)
    return hdr_transfer_for(stream.get("color_transfer"), stream.get("color_primaries"))


def get_video_info(video_path: str) -> dict:
    """Probe a media file and return the full ffprobe JSON payload."""
    cmd = [
        "ffprobe",
        "-v", "quiet",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        video_path,
    ]
    result = proc_run(cmd, timeout=FFMPEG_TIMEOUT, check=False)
    if result.returncode != 0:
        raise RuntimeError(f"ffprobe failed: {result.stderr}")
    return json.loads(result.stdout)


def has_audio_stream(video_path: str) -> bool:
    """Return True if the file has any audio stream (best-effort)."""
    try:
        info = get_video_info(video_path)
        return any(s.get("codec_type") == "audio" for s in info.get("streams", []))
    except Exception:
        # Assume yes if we can't check. Missing audio is reasonably rare
        # and downstream concat filters will surface the real error.
        return True


def parse_duration_seconds(value: object) -> Optional[float]:
    """Parse a duration-like value, rejecting non-finite / non-positive numbers."""
    try:
        parsed = float(str(value).strip())
    except Exception:
        return None
    if not math.isfinite(parsed) or parsed <= 0:
        return None
    return parsed


def get_media_duration_seconds(video_path: str, default: float = 0.0) -> float:
    """Best-effort media duration in seconds.

    Prefers the max valid duration from the format block and per-stream
    durations; falls back to `default` if nothing parseable is found.
    """
    try:
        info = get_video_info(video_path)
    except Exception:
        return default

    candidates: list[float] = []
    fmt_duration = parse_duration_seconds(info.get("format", {}).get("duration"))
    if fmt_duration is not None:
        candidates.append(fmt_duration)

    for stream in info.get("streams", []):
        stream_duration = parse_duration_seconds(stream.get("duration"))
        if stream_duration is not None:
            candidates.append(stream_duration)

    return max(candidates) if candidates else default


def get_dimensions(video_path: str) -> tuple[int, int]:
    """Return the (width, height) of the first video stream."""
    info = get_video_info(video_path)
    for stream in info.get("streams", []):
        if stream.get("codec_type") == "video":
            return int(stream["width"]), int(stream["height"])
    raise ValueError(f"No video stream found in {video_path}")


def stream_durations(video_path: str) -> tuple[float | None, float | None]:
    """Return (video_stream_duration, audio_stream_duration) in seconds."""
    try:
        info = get_video_info(video_path)
    except Exception:
        return None, None
    video_d = None
    audio_d = None
    for stream in info.get("streams", []):
        dur = parse_duration_seconds(stream.get("duration"))
        if dur is None:
            continue
        kind = stream.get("codec_type")
        if kind == "video" and video_d is None:
            video_d = dur
        elif kind == "audio" and audio_d is None:
            audio_d = dur
    return video_d, audio_d


def align_av_duration(path: str, slack: float = 0.2) -> str:
    """Trim a frozen video tail (or pad a short picture) so A/V durations match.

    Thumbnail prepend and a timed-out re-encode can leave video longer than
    audio. Trim to the shorter stream; keep the original if they already agree
    or if the rewrite fails.
    """
    video_d, audio_d = stream_durations(path)
    if video_d is None or audio_d is None:
        return path
    gap = abs(video_d - audio_d)
    if gap <= slack:
        return path
    target = min(video_d, audio_d)
    tmp = path + ".avalign.mp4"
    cmd = [
        "ffmpeg", "-y",
        "-i", path,
        "-t", f"{target:.3f}",
        "-c:v", "copy",
        "-c:a", "copy",
        "-movflags", "+faststart",
        tmp,
    ]
    try:
        result = proc_run(cmd, timeout=FFMPEG_TIMEOUT, check=False)
        if result.returncode == 0 and os.path.exists(tmp) and os.path.getsize(tmp) > 0:
            os.replace(tmp, path)
            return path
    except Exception as exc:
        log_warn("media-probe", "proxy encode failed", error=exc)
    if os.path.exists(tmp):
        try:
            os.remove(tmp)
        except OSError:
            pass
    return path

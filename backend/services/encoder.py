"""
Hardware-accelerated encoder detection and configuration.

Probes system for available encoders:
- macOS: h264_videotoolbox (M-series / Intel GPU)
- NVIDIA: h264_nvenc
- AMD: h264_amf (Windows)
- Fallback: libx264 (CPU, always available)

Returns optimal FFmpeg encoder flags for the current system.
"""

import subprocess
from utils.proc import run as proc_run, ProcError, register_flag_fallback
import platform
import tempfile
import os
import functools
import sys
from pathlib import Path

from config.paths import paths
from services import hdr_lut


@functools.lru_cache(maxsize=1)
def detect_encoders() -> dict:
    """
    Detect available hardware encoders.
    """
    system = platform.system()
    available = ["libx264"]

    candidates = []
    if system == "Darwin":
        candidates = ["h264_videotoolbox"]
    elif system == "Linux":
        candidates = ["h264_nvenc"]
    elif system == "Windows":
        candidates = ["h264_nvenc", "h264_amf", "h264_qsv"]

    for enc in candidates:
        if _test_encoder(enc):
            available.append(enc)

    priority = [
        "h264_videotoolbox",
        "h264_nvenc",
        "h264_amf",
        "h264_qsv",
        "libx264",
    ]

    best = "libx264"
    for enc in priority:
        if enc in available:
            best = enc
            break

    return {
        "available": available,
        "best": best,
        "best_flags": _get_encoder_flags(best),
        "system": system,
    }


def _test_encoder(encoder: str) -> bool:
    """
    Test if an FFmpeg encoder works by encoding a small real video to a temp file.
    Writing to /dev/null or -f null fails for some HW encoders.
    """
    tmp_out = None
    try:
        tmp_fd = tempfile.NamedTemporaryFile(suffix=".mp4", delete=False)
        tmp_out = tmp_fd.name
        tmp_fd.close()
        flags = _get_encoder_flags(encoder)
        cmd = [
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", "color=black:s=320x240:d=0.5:r=24",
            "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono",
            "-t", "0.5",
            *flags,
            "-c:a", "aac",
            "-shortest",
            tmp_out,
        ]
        result = proc_run(cmd, timeout=15, check=False)
        # Check both return code AND that the file was actually created
        return result.returncode == 0 and os.path.exists(tmp_out) and os.path.getsize(tmp_out) > 100
    except (ProcError, FileNotFoundError, OSError):
        return False
    finally:
        if tmp_out and os.path.exists(tmp_out):
            try:
                os.remove(tmp_out)
            except OSError:
                pass


# Every reframed frame says BT.709 in all three places. Left unsaid, each file
# inherited whatever the source carried, and an SD source tagged smpte170m
# came out as 601 primaries over a 709 transfer: players then guess, and phones
# and desktops guess differently. The tags go on the frames rather than on the
# encoder because ffmpeg 7 encoders copy them from the first frame and ignore
# -color_primaries and friends.
BT709_FRAMES = "setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv"

# The delivery ceiling for a 1080x1920 H.264 High short. Shorts, Reels and
# TikTok re-encode everything they get, so headroom above ~12 Mbps buys
# nothing, while a CRF with no cap spikes on grain and confetti.
DELIVERY_MAXRATE = "12M"
DELIVERY_BUFSIZE = "24M"

# Every intermediate is re-encoded at least once more, so it is kept close
# to lossless: each generation at a delivery quality softens the picture a
# little more, and three of them were visibly soft.
INTERMEDIATE_CRF = "10"


@functools.lru_cache(maxsize=None)
def ffmpeg_has_filter(name: str) -> bool:
    """Whether the ffmpeg on PATH was built with this filter."""
    try:
        result = proc_run(["ffmpeg", "-hide_banner", "-filters"], timeout=15, check=False)
    except (ProcError, FileNotFoundError, OSError):
        return False
    return any(line.split()[1:2] == [name] for line in (result.stdout or "").splitlines())


def hdr_to_sdr_filter(transfer: str, source_range: str = "tv") -> str:
    """Tone-map BT.2020 frames (HLG, PQ or SDR) to BT.709 SDR.

    zscale needs libzimg, which the bundled ffmpeg is built without. There
    HLG and PQ go through a 3D LUT from hdr_lut instead: colorspace reads
    every transfer through the SDR BT.2020 curve, so it cannot decode them.
    An SDR BT.2020 source only needs its gamut converted, which colorspace
    does natively.

    transfer: arib-std-b67, smpte2084 or bt2020-10, from source_hdr_transfer.
    source_range: tv or pc, from source_color_range.
    """
    if ffmpeg_has_filter("zscale"):
        return (
            f"zscale=tin={transfer}:min=bt2020nc:pin=bt2020:t=linear:npl=100,"
            "format=gbrpf32le,zscale=p=bt709,tonemap=hable:desat=0,"
            "zscale=t=bt709:m=bt709:r=tv,format=yuv420p"
        )
    if hdr_lut.supports(transfer):
        cube = Path(hdr_lut.cube_path(transfer, paths["cache"])).as_posix()
        return (
            f"scale=in_color_matrix=bt2020:in_range={source_range},format=gbrp16le,"
            f"lut3d=file={filter_path(cube)},"
            "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p"
        )
    return "colorspace=all=bt709:iall=bt2020"


def filter_path(path: str) -> str:
    """A file path escaped for an option value inside an ffmpeg filter graph.

    Two parsers read it: the graph splits on , ; [ ] and the filter splits its
    options on :, and each strips one level of backslashes. A Windows drive
    letter's colon is the case that breaks unescaped.
    """
    option = path.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")
    return "".join(f"\\{ch}" if ch in "\\'[],;" else ch for ch in option)


def scale_filter(
    width: int,
    height: int,
    in_matrix: str = "auto",
    options: str = "",
    hdr_transfer: str | None = None,
    source_range: str = "tv",
) -> str:
    """The scale every reframe uses: lanczos, converted to 709 and tagged so.

    A 9:16 crop of a 720p source is upscaled ~2.7x, where bicubic, ffmpeg's
    default, visibly smears edges. full_chroma_int keeps the chroma planes
    from going soft on top of that, at no measurable cost. accurate_rnd is
    left off: it took the Nativity reframe's scale from 1.1s to 2.8s.

    options: further scale options, e.g. force_original_aspect_ratio=decrease.
    hdr_transfer: set for an HDR or BT.2020 source. The scale alone converts
    only the matrix, so an iPhone HLG clip came out with 2020 primaries and
    the HLG curve under 709 tags: desaturated, with the wrong gamma.
    source_range: the source's tv or pc range, read by the tone map.
    """
    tone_map = ""
    if hdr_transfer:
        tone_map = hdr_to_sdr_filter(hdr_transfer, source_range) + ","
        in_matrix = "bt709"
    return (
        f"{tone_map}scale={width}:{height}:flags=lanczos+full_chroma_int"
        f"{':' + options if options else ''}"
        f":in_color_matrix={in_matrix}:out_color_matrix=bt709:out_range=tv,"
        f"{BT709_FRAMES}"
    )


def _get_encoder_flags(encoder: str) -> list[str]:
    """
    Get optimal FFmpeg flags for a given encoder.
    Kept minimal to avoid conflicts with filter_complex.

    Every H.264 preset states yuv420p. Left unsaid, FFmpeg picks the output
    format by negotiating with the filtergraph, and some filters answer with
    4:4:4 even when every input is 4:2:0. xfade is one of them. The encoders
    that ask for high profile then abort, because high is a 4:2:0-only profile,
    and the ones that do not ask silently write High 4:4:4 Predictive, which
    phones and every social platform refuse to play.
    """
    flags = {
        "h264_videotoolbox": [
            "-c:v", "h264_videotoolbox",
            "-b:v", "10M",
            "-maxrate", DELIVERY_MAXRATE, "-bufsize", DELIVERY_BUFSIZE,
            "-profile:v", "high",
            "-pix_fmt", "yuv420p",
            "-allow_sw", "1",          # Allow software fallback
        ],
        "h264_nvenc": [
            *nvenc_base_flags(),
            "-maxrate", DELIVERY_MAXRATE, "-bufsize", DELIVERY_BUFSIZE,
            "-profile:v", "high",
            "-pix_fmt", "yuv420p",
        ],
        "h264_amf": [
            "-c:v", "h264_amf",
            "-quality", "quality",     # Prioritize quality over speed
            "-rc", "cqp",
            "-qp_i", "18", "-qp_p", "18",
        ],
        "h264_qsv": [
            "-c:v", "h264_qsv",
            "-preset", "slow",
            "-global_quality", "18",
        ],
        "libx264": [
            "-c:v", "libx264",
            "-crf", "18",              # Near-lossless quality
            "-preset", "slow",         # Better compression at same quality
            "-maxrate", DELIVERY_MAXRATE, "-bufsize", DELIVERY_BUFSIZE,
            "-profile:v", "high",
            "-pix_fmt", "yuv420p",
        ],
    }
    return flags.get(encoder, flags["libx264"])


def intermediate_x264_flags() -> list[str]:
    """Near-lossless libx264 for a file a later step re-encodes.

    Software on every platform: on a 1080x1920 reframe, ultrafast at CRF 10
    encodes as fast as VideoToolbox did at a fixed 6 Mbps and holds SSIM
    0.996 against the unencoded crop, where VideoToolbox gave 0.994 at 6 Mbps
    and 0.995 at -q:v 80. The files are large (~35 Mbps) and live only in the
    clip's work dir.

    """
    return [
        "-c:v", "libx264",
        "-crf", INTERMEDIATE_CRF,
        "-preset", "ultrafast",
        "-profile:v", "high",
        "-pix_fmt", "yuv420p",
    ]


NVENC_CQ = os.environ.get("PODCLI_NVENC_CQ", "23")

# libx264-only options; everything else in a flag list (pix_fmt, profile,
# maxrate/bufsize, -g, muxer options) means the same to h264_nvenc.
_X264_ONLY = {"-c:v", "-crf", "-preset", "-tune", "-x264-params", "-x264opts"}


def nvenc_base_flags(cq: str | None = None) -> list[str]:
    return ["-c:v", "h264_nvenc", "-preset", "p4", "-rc", "vbr", "-cq", cq or NVENC_CQ, "-b:v", "0"]


def nvenc_available() -> bool:
    """True when the runtime probe actually encoded a frame on h264_nvenc."""
    try:
        return "h264_nvenc" in detect_encoders()["available"]
    except Exception:
        return False


def h264_flags(x264_flags: list[str], cq: str | None = None) -> list[str]:
    """Swap a libx264 flag list (option/value pairs) for h264_nvenc when NVENC works.

    Only the encoder changes: decoding stays on the CPU (no -hwaccel), so
    VP9/AV1 sources from yt-dlp never reach a GPU decoder that can't take
    them. The NVENC block is registered with utils.proc, which reruns the
    command with the original libx264 flags if the GPU encode fails.
    """
    x264_flags = list(x264_flags)
    if not nvenc_available():
        return x264_flags
    kept = []
    for i in range(0, len(x264_flags) - 1, 2):
        if x264_flags[i] not in _X264_ONLY:
            kept += x264_flags[i:i + 2]
    flags = [*nvenc_base_flags(cq), *kept]
    register_flag_fallback(flags, x264_flags)
    return flags


def intermediate_video_flags() -> list[str]:
    """intermediate_x264_flags on NVENC when available, held at the same near-lossless target."""
    return h264_flags(intermediate_x264_flags(), cq=INTERMEDIATE_CRF)


def get_video_encode_flags() -> list[str]:
    """Get the best available encoder flags. Main entry point."""
    try:
        info = detect_encoders()
        if info.get("best") == "h264_nvenc":
            from services.media_probe import cpu_flags

            register_flag_fallback(info["best_flags"], cpu_flags())
        return info["best_flags"]
    except Exception:
        # Absolute fallback: never let encoder detection break the pipeline
        print("Warning: encoder detection failed, using libx264", file=sys.stderr)
        return _get_encoder_flags("libx264")


def _encoder_cache_path() -> str:
    return os.path.join(paths["cache"], "encoder.json")


def _ffmpeg_fingerprint() -> str:
    """Cheap fingerprint (path + mtime) to invalidate cache when ffmpeg changes."""
    import shutil
    ffbin = os.environ.get("PODCLI_FFMPEG") or shutil.which("ffmpeg") or "ffmpeg"
    try:
        st = os.stat(ffbin)
        return f"{ffbin}:{int(st.st_mtime)}:{st.st_size}"
    except OSError:
        return ffbin


def get_encoder_info() -> dict:
    """Get full encoder detection info (for UI/logging).

    Cached under paths["cache"]/encoder.json keyed by ffmpeg binary fingerprint.
    Encoder probing runs ffmpeg twice (~1.6s on macOS), huge startup win.
    """
    import json
    cache_path = _encoder_cache_path()
    fp = _ffmpeg_fingerprint()

    try:
        with open(cache_path, encoding="utf-8") as f:
            cached = json.load(f)
        if cached.get("fingerprint") == fp and cached.get("system") == platform.system():
            return cached["info"]
    except (OSError, ValueError, KeyError):
        pass

    try:
        info = detect_encoders()
    except Exception:
        info = {"available": ["libx264"], "best": "libx264",
                "best_flags": _get_encoder_flags("libx264"),
                "system": platform.system()}

    try:
        os.makedirs(os.path.dirname(cache_path), exist_ok=True)
        with open(cache_path, "w", encoding="utf-8") as f:
            json.dump({"fingerprint": fp, "system": platform.system(), "info": info}, f)
    except OSError:
        pass

    return info

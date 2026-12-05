"""Find a logo burned into a corner of the source, so a vertical crop can cover
it rather than show half of it.

A 9:16 crop of a 16:9 episode only ever holds a corner logo whole when the
crop happens to sit at that edge. Everywhere else it slices it, and a clip that
opens on "PTECH ODED" looks like a mistake. Covering it costs nothing: the show
puts its own logo on the clip in a place the clip chose.

A logo is the one thing in an edited episode that never moves: across samples
from the whole recording, through camera changes and layout switches, its
pixels stay put while everything around them changes. One clip's own segment
cannot tell that apart from a plain wall, so this reads the whole episode,
once, and remembers the answer.
"""
import json
import os
import tempfile
from typing import Optional

from config.paths import paths
from services.media_probe import get_media_duration_seconds
from utils.proc import run as proc_run

SAMPLES = 16
WIDTH = 480
# A corner is the outer quarter across and the outer fifth down.
CORNER_W = 0.28
CORNER_H = 0.22
# Fewer still edge pixels than this in a corner is a wall, not a logo.
MIN_EDGE_PIXELS = 80


def _cache_path(video_path: str) -> str:
    from services.transcript_packer import compute_cache_hash

    return os.path.join(paths["home"], "data", "cache", "logos", f"{compute_cache_hash(video_path)}.json")


def _frames(video_path: str, duration: float):
    import numpy as np

    frames = []
    with tempfile.TemporaryDirectory(prefix="podcli_logo_") as tmp:
        for i in range(SAMPLES):
            at = duration * (0.05 + 0.9 * i / (SAMPLES - 1))
            out = os.path.join(tmp, f"{i}.gray")
            proc_run(["ffmpeg", "-y", "-v", "error", "-ss", f"{at:.2f}", "-i", video_path,
                      "-frames:v", "1", "-vf", f"scale={WIDTH}:-2,format=gray", "-f", "rawvideo", out],
                     timeout=60, check=False)
            if os.path.exists(out):
                data = np.fromfile(out, dtype=np.uint8)
                if len(data) and len(data) % WIDTH == 0:
                    frames.append(data.reshape(-1, WIDTH).astype(np.float32))
    heights = {f.shape[0] for f in frames}
    return np.stack(frames) if len(frames) >= 8 and len(heights) == 1 else None


def _detect(video_path: str) -> Optional[dict]:
    import numpy as np

    duration = get_media_duration_seconds(video_path) or 0
    if duration < 60:
        return None
    stack = _frames(video_path, duration)
    if stack is None:
        return None
    h, w = stack.shape[1:]
    # A recording from one locked-off camera keeps its wall still too, and then
    # stillness says nothing about what is a logo.
    if float(np.median(stack.std(axis=0))) < 12:
        return None
    still = stack.std(axis=0) < 6
    median = np.median(stack, axis=0)
    gy, gx = np.gradient(median)
    edges = np.hypot(gx, gy) > 30
    marks = still & edges

    cw, ch = int(w * CORNER_W), int(h * CORNER_H)
    best = None
    for x0, y0 in ((0, 0), (w - cw, 0), (0, h - ch), (w - cw, h - ch)):
        ys, xs = np.nonzero(marks[y0:y0 + ch, x0:x0 + cw])
        if len(xs) < MIN_EDGE_PIXELS or (best and len(xs) <= best[0]):
            continue
        best = (len(xs), x0 + xs.min(), y0 + ys.min(), x0 + xs.max(), y0 + ys.max())
    if not best:
        return None
    _, x1, y1, x2, y2 = best
    return {"x": float(x1 / w), "y": float(y1 / h), "w": float((x2 - x1) / w), "h": float((y2 - y1) / h)}


def burned_logo(video_path: str) -> Optional[dict]:
    """The corner logo's box as fractions of the frame, or None. Read once per video."""
    cache = _cache_path(video_path)
    try:
        with open(cache, encoding="utf-8") as fh:
            return json.load(fh).get("box")
    except (OSError, ValueError):
        pass
    try:
        box = _detect(video_path)
    except Exception:
        box = None
    os.makedirs(os.path.dirname(cache), exist_ok=True)
    with open(cache, "w", encoding="utf-8") as fh:
        json.dump({"box": box}, fh)
    return box


def cover_filter(box: Optional[dict], width: int, height: int) -> Optional[str]:
    """An ffmpeg delogo filter over the box, padded, kept inside the frame as delogo needs."""
    if not box:
        return None
    pad = 0.012
    x = max(1, int((box["x"] - pad) * width))
    y = max(1, int((box["y"] - pad) * height))
    w = min(width - x - 2, int((box["w"] + 2 * pad) * width))
    h = min(height - y - 2, int((box["h"] + 2 * pad) * height))
    if w < 8 or h < 8:
        return None
    return f"delogo=x={x}:y={y}:w={w}:h={h}"

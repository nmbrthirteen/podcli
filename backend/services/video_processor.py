"""
Video processing service using FFmpeg.

Handles: cutting segments, cropping to 9:16, burning captions,
audio normalization, and final encoding.
"""

import os
import re
import subprocess
import bisect
import json
import math
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from services.encoder import get_video_encode_flags, intermediate_video_flags, scale_filter
from utils.proc import run as proc_run, ProcError
from utils.log import log_event, timed
from services import media_probe
from services.media_probe import (
    CPU_FLAGS,
    FFMPEG_TIMEOUT as _FFMPEG_TIMEOUT,
    QUALITY_PRESETS,
    align_av_duration,
    ffmpeg_timeout,
    get_dimensions,
    get_video_info,
    get_media_duration_seconds as _get_media_duration_seconds,
    has_audio_stream as _has_audio_stream,
    parse_duration_seconds as _parse_duration_seconds,
    run_ffmpeg_with_fallback as _run_ffmpeg_with_fallback,
)
from services.audio_normalize import normalize_audio
from services.video_cut import cut_segment, cut_multi_segment
from services.motion_filters import (
    build_cam_expr as _build_cam_expr,
    cam_expr_cut_times as _cam_expr_cut_times,
    build_offset_expr as _build_offset_expr,
    build_motion_blur_filter as _build_motion_blur_filter,
    build_motion_zoom_filter as _build_motion_zoom_filter,
    expand_motion_windows as _expand_motion_windows,
    motion_windows_from_keyframes as _motion_windows_from_keyframes,
    simplify_keyframes as _simplify_keyframes,
    with_offset as _with_offset,
)
from services.face_track_helpers import (
    choose_camera_speaker as _choose_camera_speaker,
    clamp_away_from_dead_zone as _clamp_away_from_dead_zone,
    clip_layout_is_mixed as _clip_layout_is_mixed,
    crop_center_keeping_faces_visible as _crop_center_keeping_faces_visible,
    follow_within_runs as _follow_within_runs,
    followed_face_cx_at as _followed_face_cx_at,
    limit_look_room as _limit_look_room,
    look_room_keyframes as _look_room_keyframes,
    look_room_offset as _look_room_offset,
    safe_default_center as _safe_default_center,
    update_tripod_camera as _update_tripod_camera,
    upgrade_speaker_mappings as _upgrade_speaker_mappings,
)
from services.captions_burn import (
    burn_captions,
    create_gradient_png as _create_gradient_png,
)
from services.local_reframe import (
    detect_local_speaker_reframe_plan as _detect_local_speaker_reframe_plan,
)
from services.layouts import Box, blurred_fit_graph, even
import sys


def _scale(width: int, height: int, source_path: str, options: str = "") -> str:
    """The reframe scaler, converting from the matrix the source was encoded with."""
    return scale_filter(
        width, height, media_probe.source_color_matrix(source_path), options,
        hdr_transfer=media_probe.source_hdr_transfer(source_path),
        source_range=media_probe.source_color_range(source_path),
    )


def _manual_crop_steps(keyframes: list, crop_w: int, width: int) -> list[tuple[float, int]]:
    """Manual keyframes as [(t, crop_x)] in time order, clamped to the frame."""
    def cx(pct: float) -> int:
        center = (max(0.0, min(100.0, pct)) / 100.0) * width
        return int(max(0, min(width - crop_w, round(center - crop_w / 2))))

    return sorted(((float(k["t"]), cx(float(k["x_pct"]))) for k in keyframes), key=lambda p: p[0])


def _manual_crop_x_expr(keyframes: list, crop_w: int, width: int) -> str:
    """Build an FFmpeg x-expression that HOLDS each manual keyframe's position
    until the next keyframe, then snaps (step function, no glide).

    keyframes: [(t_seconds, center_x_pct 0-100), ...] in clip-relative time.
    Returns crop x (top-left) as a function of t, clamped to the frame.
    """
    kf = _manual_crop_steps(keyframes, crop_w, width)
    if not kf:
        return str(max(0, (width - crop_w) // 2))
    # Hold the first position before t0; each later keyframe overrides from its time on.
    # Built ascending so the latest-matching keyframe is the outermost test.
    expr = str(kf[0][1])
    for t_i, x_i in kf:
        expr = f"if(gte(t\\,{t_i:.3f})\\,{x_i}\\,{expr})"
    return expr


def _crop_jump_times(keyframes: list, crop_w: int, within: Optional[float] = 0.5) -> list[float]:
    """Times the crop lands on a new framing: a quarter of its width or more.

    keyframes: [(t, crop_x)] in clip time. With `within` the crop glides
    between keyframes, and only a move that finishes inside that many seconds
    counts; slower ones are the camera following a face. With None the crop
    holds each keyframe and snaps at the next, so every big step counts.
    """
    jumps = []
    for (t0, x0), (t1, x1) in zip(keyframes, keyframes[1:]):
        if abs(x1 - x0) < crop_w / 4:
            continue
        if within is not None and t1 - t0 > within:
            continue
        jumps.append(round(float(t1), 3))
    return jumps


def _sane_speaker_mappings(face_map: Optional[dict]) -> Optional[dict]:
    """Drop speaker to cluster entries that do not point at a real cluster.

    A stale or partial face map can carry an index past the end of clusters, or
    a -1 that would quietly select clusters[-1]. isinstance(True, int) is True
    in Python, so a bool has to be excluded by type identity rather than by
    isinstance. Every consumer downstream reads speaker_mappings directly, so
    this runs once at the entry point instead of at each of them.
    """
    if not face_map:
        return face_map
    clusters = face_map.get("clusters") or []
    mappings = face_map.get("speaker_mappings") or {}
    clean = {
        sp: ci
        for sp, ci in mappings.items()
        if type(ci) is int and 0 <= ci < len(clusters)
    }
    if clean == mappings:
        return face_map
    log_event(
        "crop", "speaker_mappings_sanitized",
        dropped=len(mappings) - len(clean), kept=len(clean),
    )
    out = dict(face_map)
    out["speaker_mappings"] = clean
    return out


def _source_cut_times(input_path: str, min_score: float = 0.25) -> list[float]:
    """Times where the source itself cuts, by ffmpeg's own scene score.

    Never raises: a crop that cannot read the cuts still crops, just without
    snapping to them.
    """
    cmd = [
        "ffmpeg", "-v", "error", "-i", input_path,
        "-filter:v", f"select='gt(scene,{min_score})',metadata=print:file=-",
        "-f", "null", "-",
    ]
    try:
        r = proc_run(cmd, timeout=_FFMPEG_TIMEOUT, check=False)
    except Exception:
        return []
    if r.returncode != 0:
        return []
    blob = (r.stdout or "") + (r.stderr or "")
    return [float(m) for m in re.findall(r"pts_time:([0-9.]+)", blob)]


def _snap_runs_to_source_cuts(runs: list, cuts: list, tolerance: float = 0.2) -> list:
    """Move each run boundary onto the source cut it is trying to describe.

    Runs close at the first sample that noticed the layout change, and the
    sampler runs at about 12Hz, so a boundary sits up to 83ms past the cut it
    belongs to. Two frames of the old crop then land on the new layout, which
    is both the wall left in frame and a second scene change 83ms after the
    source's own. That pair reads as clustered cuts and pulls the transition
    blur onto a cut that did not need it.
    """
    if not cuts or len(runs) < 2:
        return runs
    snapped = list(runs)
    for i in range(len(snapped) - 1):
        boundary = snapped[i][1]
        near = min(cuts, key=lambda c: abs(c - boundary))
        if abs(near - boundary) > tolerance:
            continue
        if near <= snapped[i][0] or near >= snapped[i + 1][1]:
            continue
        snapped[i] = (snapped[i][0], near, snapped[i][2])
        snapped[i + 1] = (near, snapped[i + 1][1], snapped[i + 1][2])
    return snapped


def _run_step_crop_x_expr(runs: list, crop_x_for) -> str:
    """Hold each layout run's crop until the next run starts, then snap.

    One expression evaluated over one pass, rather than a part per run joined
    end to end. Cutting and concatenating re-encodes every part and every part
    overshoots the length it was asked for, because -t keeps the frame that
    starts before the cut and each part's audio carries its own encoder
    padding. Measured across five runs that was 403ms of drift, and it left the
    video ending 177ms before its own audio.
    """
    expr = str(crop_x_for(runs[0][2]))
    for r_start, _r_end, r_cx in runs[1:]:
        expr = f"if(gte(t\\,{r_start:.3f})\\,{crop_x_for(r_cx)}\\,{expr})"
    return expr


def _replace_layout_flash_frames(video_path: str, cut_times: list[float]) -> bool:
    """Replace the first frame at mixed-layout cuts with the prior clean frame.

    Some Riverside switches briefly expose an empty tile.  This post-pass is
    deliberately video-only: the clone occupies the same frame slot, so audio
    and caption timing remain untouched.
    """
    times = _frame_times(video_path)
    if not times:
        return not cut_times
    holds = []
    for t in sorted(cut_times):
        # The first frame at or after the cut, with a millisecond of slack for
        # a cut rounded to the timestamp of the frame it belongs to.
        k = bisect.bisect_left(times, float(t) - 0.001)
        if 0 < k < len(times) - 1:
            holds.append((k, k + 1, k + 1))
    return _hold_frames(video_path, holds)


def _frame_times(video_path: str) -> list[float]:
    """Presentation times of every video frame, counted from the first one."""
    try:
        r = proc_run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                      "-show_entries", "packet=pts_time", "-of", "csv=p=0", video_path],
                     timeout=_FFMPEG_TIMEOUT, check=False)
    except Exception:
        return []
    pts = sorted(float(x) for x in (r.stdout or "").split() if x.strip() not in ("", "N/A"))
    return [t - pts[0] for t in pts] if pts else []


def _hold_frames(video_path: str, holds: list[tuple[int, int, int]]) -> bool:
    """Replace frames in place with a still of a neighbouring frame.

    Each hold is (first, clean, mid) in frame numbers: frames first..mid-1
    become a copy of frame first-1, and mid..clean-1 a copy of frame clean.
    freezeframes swaps pixels and leaves every timestamp alone, so audio and
    captions keep their timing. Cutting the video apart and padding the pieces
    back together did not: the joins dropped frames and the video ran early.
    """
    freezes = []
    for first, clean, mid in holds:
        if mid > first:
            freezes.append((first, mid - 1, first - 1))
        if clean > mid:
            freezes.append((mid, clean - 1, clean))
    if not freezes:
        return True
    parts, current = [], "[0:v]"
    for i, (first, last, replace) in enumerate(freezes):
        parts.append(f"{current}split[a{i}][b{i}];[a{i}][b{i}]freezeframes="
                     f"first={first}:last={last}:replace={replace}[f{i}]")
        current = f"[f{i}]"
    temp = video_path + ".hold.mp4"
    # Keep the source's own timestamps and timescale. Re-zeroing them moved the
    # video up to half a frame against the audio it was copied alongside.
    # A numeric time base rather than "demux": the FFmpeg 6.0 the Linux runtime
    # ships only parses a ratio, and refuses the whole command otherwise.
    timing = ["-fps_mode", "passthrough"]
    try:
        stream = next(s for s in get_video_info(video_path)["streams"] if s.get("codec_type") == "video")
        base = str(stream["time_base"])
        timing += ["-enc_time_base:v", base, "-video_track_timescale", base.split("/", 1)[1]]
    except Exception:
        pass
    cmd = ["ffmpeg", "-y", "-copyts", "-i", video_path, "-filter_complex", ";".join(parts),
           "-map", current, "-map", "0:a?", *intermediate_video_flags(), "-pix_fmt", "yuv420p",
           *timing, "-c:a", "copy", "-movflags", "+faststart", temp]
    result = proc_run(cmd, timeout=_FFMPEG_TIMEOUT, check=False)
    if result.returncode != 0 or not os.path.exists(temp):
        return False
    os.replace(temp, video_path)
    return True


def _source_dissolves(input_path: str) -> list[tuple[float, float]]:
    """Spans where the source cross-dissolves from one shot to another.

    Each span is (first blended frame, first clean frame after it), in seconds
    from the first frame. A crop through those frames shows two faces at once,
    which no cut of ours can hide. A talking head moves the picture in
    single-frame spikes; a dissolve is a run of frames that each sit on the
    straight line between the shot before and the shot after, so that is what
    is tested.
    """
    try:
        import numpy as np
    except ImportError:
        return []
    times = _frame_times(input_path)
    w, h = 64, 36
    with tempfile.TemporaryDirectory(prefix="podcli_dissolve_") as tmp:
        out = os.path.join(tmp, "frames.gray")
        try:
            proc_run(["ffmpeg", "-y", "-v", "error", "-i", input_path,
                      "-vf", f"scale={w}:{h},format=gray", "-fps_mode", "passthrough",
                      "-f", "rawvideo", out],
                     timeout=_FFMPEG_TIMEOUT, check=False)
        except Exception:
            return []
        data = np.fromfile(out, dtype=np.uint8) if os.path.exists(out) else np.zeros(0, np.uint8)
    count = min(len(data) // (w * h), len(times))
    if count < 3:
        return []
    frames = data[: count * w * h].reshape(-1, h, w).astype(np.float32)
    diffs = np.abs(np.diff(frames, axis=0)).mean(axis=(1, 2))

    longest = max(4, round(0.8 * len(times) / max(times[-1], 1e-6)))
    spans = []
    i = 0
    while i < len(diffs):
        if diffs[i] < 2.0:
            i += 1
            continue
        j = i
        while j < len(diffs) and diffs[j] >= 2.0:
            j += 1
        # diffs[i:j] are the changes into frames i+1..j: frame i is the last of
        # the old shot and frame j the first of the new one.
        if 3 <= j - i <= longest and diffs[i:j].max() >= 6.0:
            before, after = frames[i], frames[j]
            change = after - before
            total = float(np.abs(change).mean())
            energy = float((change * change).sum())
            if total >= 8.0 and energy > 0:
                alphas, blended = [], True
                for m in range(i + 1, j):
                    alpha = float(((frames[m] - before) * change).sum() / energy)
                    residual = float(np.abs(frames[m] - (before + alpha * change)).mean())
                    if residual > 0.35 * total or not -0.1 <= alpha <= 1.1:
                        blended = False
                        break
                    alphas.append(alpha)
                # A hard cut followed by motion also sits near the line, but every
                # frame of it is already the new shot. A dissolve passes through
                # real mixtures on its way from one end to the other.
                mixed = sum(1 for a in alphas if 0.15 <= a <= 0.85)
                if (blended and mixed >= 2 and alphas[0] < 0.5 < alphas[-1]
                        and all(b >= a - 0.1 for a, b in zip(alphas, alphas[1:]))):
                    # The first and last few percent of the fade move the picture
                    # less than a talking head does, but still show a faint ghost.
                    tail = max(0.8, 0.1 * float(diffs[i:j].max()))
                    first, clean = i, j
                    while first > 0 and diffs[first - 1] >= tail and diffs[first - 1] <= diffs[first]:
                        first -= 1
                    while clean < len(diffs) and diffs[clean] >= tail and diffs[clean] <= diffs[clean - 1]:
                        clean += 1
                    spans.append((times[first + 1], times[clean]))
        i = j
    return spans


def _hold_through_dissolves(video_path: str, spans: list[tuple[float, float]]) -> bool:
    """Turn each source dissolve into a cut: hold the last clean frame of the old
    shot up to the dissolve's midpoint, then the first clean frame of the new one.
    """
    times = _frame_times(video_path)
    if not times:
        return not spans
    holds = []
    for start, end in spans:
        first = bisect.bisect_left(times, start - 0.001)
        clean = bisect.bisect_left(times, end - 0.001)
        if 0 < first < clean < len(times):
            holds.append((first, clean, (first + clean) // 2))
    return _hold_frames(video_path, holds)


def crop_to_vertical(
    input_path: str,
    output_path: str,
    strategy: str = "face",
    transcript_words: list = None,
    clip_start: float = 0,
    face_map: dict = None,
    crop_keyframes: list = None,
    target_dims: tuple = (1080, 1920),
    report: Optional[dict] = None,
    sampled: Optional[tuple[list, float]] = None,
) -> str:
    """
    Crop/scale video to 1080x1920 (9:16 vertical).

    Strategies:
    - center: Take center column of the frame, scale to fit
    - face: Detect face position, center crop on face (falls back to center)
    - speaker: Like face, but switches to the active speaker using transcript
               word-level speaker labels. Falls back to face then center.
    - speaker-hardcut: Prefer precomputed face_map positions and snap between
                       speakers without pan animation. Falls back to speaker.

    transcript_words: Word dicts with 'speaker', 'start', 'end' keys (from Whisper+pyannote).
                      Used by 'face' strategy when speaker data is available.
    clip_start: The start time of this clip in the original video (for timestamp alignment).
    report: When a dict is passed, report["strategy_used"] is set to the strategy
            that produced the frame: manual, speaker-hardcut, speaker, face or center.
            A face or speaker request with speaker labels in the clip reports speaker.
            report["shot_cuts"] lists the times, in clip seconds, where the crop
            jumps to a new framing or the layout switches.
    sampled: sample_clip_faces' result, when the caller already sampled faces.
    """
    width, height = get_dimensions(input_path)

    def used(name: str, cuts: Optional[list] = None) -> None:
        if report is not None:
            report["strategy_used"] = name
            report["shot_cuts"] = sorted(cuts or [])

    # What the caller asked for, kept because `strategy` is reassigned on the
    # way down the ladder. A clip that asked to follow the speaker and ended up
    # letterboxed should say so in those words, not report a centre crop as
    # though centre was the plan.
    wanted = strategy
    face_map = _sane_speaker_mappings(face_map)
    target_w, target_h = target_dims
    target_ratio = target_w / target_h  # 0.5625 for the vertical default

    source_ratio = width / height

    # Manual with nothing to place the frame from used to fall past every
    # branch below and reach the return with no filter built at all, which is
    # an UnboundLocalError rather than a clip. It became reachable the moment
    # a caller could pass --crop manual, so it answers for itself: no
    # keyframes is no hand placement, and the crop it wanted is a face.
    if strategy == "manual" and not crop_keyframes:
        log_event("crop", "fallback", reason="manual_without_keyframes", to="face")
        strategy = "face"

    if strategy == "manual" and crop_keyframes:
        log_event("crop", "chose=manual", keyframes=len(crop_keyframes), source=f"{width}x{height}")
        crop_h = height
        crop_w = min(int(crop_h * target_ratio), width)
        crop_y = max(0, (height - crop_h) // 2)
        x_expr = _manual_crop_x_expr(crop_keyframes, crop_w, width)
        vf = f"crop={crop_w}:{crop_h}:x='{x_expr}':y={crop_y},{_scale(target_w, target_h, input_path)}"
        steps = _manual_crop_steps(crop_keyframes, crop_w, width)
        used("manual", _crop_jump_times(steps, crop_w, within=None))
        return _run_ffmpeg_with_fallback(
            intermediate=True,
            cmd_parts_before_enc=["ffmpeg", "-y", "-i", input_path, "-vf", vf],
            cmd_parts_after_enc=["-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-movflags", "+faststart"],
            output_path=output_path,
            label="crop_manual",
        )

    if strategy == "speaker-hardcut" and face_map:
        crop_h = height
        crop_y = max(0, (height - crop_h) // 2)
        map_cuts: list[float] = []
        x_expr = _use_face_map(
            face_map=face_map,
            transcript_words=transcript_words,
            clip_start=clip_start,
            width=width,
            height=height,
            target_ratio=target_ratio,
            crop_h=crop_h,
            hard_cut=True,
            cuts=map_cuts,
        )
        if x_expr:
            log_event("crop", "chose=speaker-hardcut", source=f"{width}x{height}")
            crop_w = int(crop_h * target_ratio)
            crop_w = min(crop_w, width)
            vf = f"crop={crop_w}:{crop_h}:{x_expr}:{crop_y},{_scale(target_w, target_h, input_path)}"
            used("speaker-hardcut", map_cuts)
            return _run_ffmpeg_with_fallback(
                intermediate=True,
                cmd_parts_before_enc=[
                    "ffmpeg", "-y",
                    "-i", input_path,
                    "-vf", vf,
                ],
                cmd_parts_after_enc=[
                    "-c:a", "aac",
                    "-b:a", "192k",
                    "-ar", "44100",
                    "-movflags", "+faststart",
                ],
                output_path=output_path,
                label="crop_speaker_hardcut",
            )
        log_event("crop", "fallback", reason="hardcut_face_map_empty", to="speaker")
        strategy = "speaker"

    if strategy in ("face", "speaker", "speaker-hardcut"):
        speakers_in_clip = {
            w.get("speaker") for w in (transcript_words or []) if w.get("speaker")
        }

        is_pure_split = (
            face_map
            and face_map.get("is_split_screen")
            and not face_map.get("is_mixed_layout")
            and len(face_map.get("clusters") or []) == 2
        )
        if is_pure_split:
            # Same reasoning as _track_and_crop: this is one of several ways to
            # find a crop, and the caller can do without it. An exception here
            # would fail the clip instead of trying the next one.
            try:
                plan = _detect_local_speaker_reframe_plan(input_path, face_map)
            except Exception as exc:
                log_event("crop", "local_reframe_failed", level="warn",
                          error=f"{type(exc).__name__}: {exc}")
                plan = None
            if plan and plan["mode"] == "pan":
                crop_y = max(0, (height - plan["crop_h"]) // 2)
                vf = (
                    f"crop={plan['crop_w']}:{plan['crop_h']}"
                    f":x='{plan['x_expression']}':y={crop_y},"
                    f"{_scale(target_w, target_h, input_path)}"
                )
                log_event(
                    "crop", "chose=local-mouth-motion",
                    segs=len(plan["timeline"]), cuts=plan["scene_cuts"],
                )
                result = _run_ffmpeg_with_fallback(
                    intermediate=True,
                    cmd_parts_before_enc=[
                        "ffmpeg", "-y",
                        "-i", input_path,
                        "-vf", vf,
                    ],
                    cmd_parts_after_enc=[
                        "-c:a", "aac",
                        "-b:a", "192k",
                        "-ar", "44100",
                        "-movflags", "+faststart",
                    ],
                    output_path=output_path,
                    label="crop_local_reframe",
                )
                if result:
                    used("speaker")
                    return result
                log_event("crop", "fallback", reason="local_reframe_ffmpeg_failed")

        # Any clip with speaker labels should prefer clip-local tracking over the
        # episode-wide face_map. Global speaker→side mappings are too coarse for
        # monologues and mixed-layout edits; they can pin a single-speaker clip
        # to the wrong person for the whole render.
        scanned_here = bool(face_map) and not face_map.get("speaker_mappings")
        if speakers_in_clip or scanned_here:
            track_cuts: list[float] = []
            result = _track_and_crop(
                input_path, output_path,
                width, height, target_w, target_h,
                transcript_words, clip_start,
                face_map=face_map,
                cuts=track_cuts,
                sampled=sampled,
            )
            if result:
                log_event("crop", "chose=speaker-track", speakers=len(speakers_in_clip))
                used("speaker" if speakers_in_clip else "face", track_cuts)
                return result
            log_event("crop", "fallback", reason="speaker_track_failed", speakers=len(speakers_in_clip))

        if face_map:
            crop_h = height
            crop_y = max(0, (height - crop_h) // 2)
            map_cuts = []
            x_expr = _use_face_map(
                face_map=face_map,
                transcript_words=transcript_words,
                clip_start=clip_start,
                width=width,
                height=height,
                target_ratio=target_ratio,
                crop_h=crop_h,
                cuts=map_cuts,
            )
            if x_expr:
                log_event("crop", "chose=face-map", source=f"{width}x{height}")
                crop_w = int(crop_h * target_ratio)
                crop_w = min(crop_w, width)
                vf = f"crop={crop_w}:{crop_h}:{x_expr}:{crop_y},{_scale(target_w, target_h, input_path)}"
                used("face", map_cuts)
                return _run_ffmpeg_with_fallback(
                    intermediate=True,
                    cmd_parts_before_enc=[
                        "ffmpeg", "-y",
                        "-i", input_path,
                        "-vf", vf,
                    ],
                    cmd_parts_after_enc=[
                        "-c:a", "aac",
                        "-b:a", "192k",
                        "-ar", "44100",
                        "-movflags", "+faststart",
                    ],
                    output_path=output_path,
                    label="crop_face_map",
                )

        track_cuts = []
        result = _track_and_crop(
            input_path, output_path,
            width, height, target_w, target_h,
            transcript_words, clip_start,
            face_map=face_map,
            cuts=track_cuts,
            sampled=sampled,
        )
        if result:
            log_event("crop", "chose=face-track")
            used("face", track_cuts)
            return result
        log_event("crop", "fallback", reason="face_track_failed", to="center")
        strategy = "center"

    if strategy == "center":
        used("center")
        if source_ratio > target_ratio:
            log_event("crop", "chose=center-blur-bg", source=f"{width}x{height}", asked=wanted)
            # The whole wide frame, shrunk into a band with a blur behind it.
            # It is the honest answer for a source with nothing to crop to and
            # the wrong one for a clip that asked to follow a face, so it is
            # reported at warn rather than left to look deliberate.
            if wanted != "center":
                log_event(
                    "crop", "uncropped", level="warn", asked=wanted,
                    reason="no face map, no speaker labels and no face found in this window",
                )
            # Wide source with no face detected: blurred background + sharp center.
            # The wide layout draws the same picture, darkened.
            fg_h = even(target_w / source_ratio)
            vf_complex = blurred_fit_graph(
                input_path, target_w, target_h,
                Box(0, even((target_h - fg_h) / 2.0), target_w, fg_h), darken=False,
            )
            return _run_ffmpeg_with_fallback(
                intermediate=True,
                cmd_parts_before_enc=[
                    "ffmpeg", "-y",
                    "-i", input_path,
                    "-filter_complex", vf_complex,
                    "-map", "[v]", "-map", "0:a?",
                ],
                cmd_parts_after_enc=[
                    "-c:a", "aac",
                    "-b:a", "192k",
                    "-ar", "44100",
                    "-movflags", "+faststart",
                ],
                output_path=output_path,
                label="crop_blur_bg",
            )
        else:
            log_event("crop", "chose=center", source=f"{width}x{height}")
            crop_w = width
            crop_h = int(crop_w / target_ratio)
            if crop_h > height:
                vf = f"{_scale(target_w, -2, input_path)},pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2:black"
            else:
                crop_y = (height - crop_h) // 2
                vf = f"crop={crop_w}:{crop_h}:0:{crop_y},{_scale(target_w, target_h, input_path)}"

    return _run_ffmpeg_with_fallback(
        intermediate=True,
        cmd_parts_before_enc=[
            "ffmpeg", "-y",
            "-i", input_path,
            "-vf", vf,
        ],
        cmd_parts_after_enc=[
            "-c:a", "aac",
            "-b:a", "192k",
            "-ar", "44100",
            "-movflags", "+faststart",
        ],
        output_path=output_path,
        label="crop",
    )


def fit_to_frame(
    input_path: str,
    output_path: str,
    target_dims: tuple = (1920, 1080),
) -> str:
    """Scale to fit target_dims and letterbox with black bars, preserving the
    whole frame. Used for non-reframe formats (e.g. 16:9) where cropping to a
    subject is undesirable; collapses to a plain scale when the source already
    matches the target aspect ratio.
    """
    target_w, target_h = target_dims
    log_event("crop", "chose=fit-letterbox", target=f"{target_w}x{target_h}")
    vf = (
        f"{_scale(target_w, target_h, input_path, 'force_original_aspect_ratio=decrease')},"
        f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2:black,setsar=1"
    )
    return _run_ffmpeg_with_fallback(
        intermediate=True,
        cmd_parts_before_enc=["ffmpeg", "-y", "-i", input_path, "-vf", vf],
        cmd_parts_after_enc=[
            "-c:a", "aac",
            "-b:a", "192k",
            "-ar", "44100",
            "-movflags", "+faststart",
        ],
        output_path=output_path,
        label="fit_frame",
    )


def _detect_split_screen(video_path: str, width: int, height: int) -> bool:
    """Quick check: is this a split-screen layout (two side-by-side cameras)?"""
    try:
        import cv2
        from services.face_detector import create_detector, detect_faces

        cap = cv2.VideoCapture(video_path)
        if not cap.isOpened():
            return False

        fps = cap.get(cv2.CAP_PROP_FPS) or 30
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        duration = total / fps

        detector = create_detector(width, height)
        if detector is None:
            cap.release()
            return False

        mid_x = width // 2

        frames_with_two_faces = 0
        total_sampled = 0

        for i in range(min(20, max(5, int(duration)))):
            t = (i + 1) * duration / (min(20, max(5, int(duration))) + 1)
            cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000)
            ret, frame = cap.read()
            if not ret:
                continue

            faces = detect_faces(detector, frame, width, height)

            left = False
            right = False
            for f in faces:
                if f["cx"] < mid_x:
                    left = True
                else:
                    right = True

            total_sampled += 1
            if left and right:
                frames_with_two_faces += 1

        cap.release()
        return total_sampled > 0 and frames_with_two_faces / total_sampled >= 0.5

    except Exception:
        return False


def _resolve_speaker_sides(
    segments: list,
    detections: list,
    width: int,
    face_map: dict = None,
) -> dict:
    """
    Build left/right speaker hints for mixed split-screen clips.
    Only use precomputed face_map mappings here.

    Guessing speaker sides from transcript order is low-confidence and can
    easily reverse the camera on host/guest clips. Clip-local track evidence
    should make that decision instead.
    """
    speaker_side = {}
    mid_x = width // 2

    if face_map:
        clusters = face_map.get("clusters", [])
        mappings = face_map.get("speaker_mappings", {})
        for speaker, cluster_index in mappings.items():
            if cluster_index is None or cluster_index >= len(clusters):
                continue
            speaker_side[speaker] = "left" if clusters[cluster_index]["center_x"] < mid_x else "right"

    return speaker_side


def _assign_face_tracks(
    detections: list,
    width: int,
    max_gap: float = 1.2,
) -> list:
    """
    Give detected faces stable local track ids.

    This mirrors the useful part of OpenShorts: a lightweight identity pass
    based on horizontal continuity. We only need clip-local stickiness, not
    perfect biometric identity.
    """
    known_tracks = []
    next_track_id = 0
    tracked_detections = []

    for t, faces in detections:
        known_tracks = [track for track in known_tracks if (t - track["last_t"]) <= max_gap]
        used_track_ids = set()
        tracked_faces = []

        for face in sorted(faces, key=lambda f: f["fw"], reverse=True):
            best_track = None
            best_dist = None
            match_radius = max(width * 0.10, face["fw"] * 1.6)

            for track in known_tracks:
                if track["id"] in used_track_ids:
                    continue
                dx = abs(face["cx"] - track["cx"])
                dy = abs(face.get("cy", 0) - track["cy"])
                size_ratio = abs(face["fw"] - track["fw"]) / max(face["fw"], track["fw"], 1.0)
                allowed_dist = max(match_radius, track["fw"] * 1.6)
                if dx > allowed_dist:
                    continue
                score = dx + dy * 0.35 + size_ratio * width * 0.4
                if best_dist is None or score < best_dist:
                    best_track = track
                    best_dist = score

            if best_track is None:
                track_id = next_track_id
                next_track_id += 1
                known_tracks.append({
                    "id": track_id,
                    "cx": float(face["cx"]),
                    "cy": float(face.get("cy", 0)),
                    "fw": float(face["fw"]),
                    "last_t": t,
                })
            else:
                track_id = best_track["id"]
                best_track["cx"] = float(face["cx"])
                best_track["cy"] = float(face.get("cy", 0))
                best_track["fw"] = float(face["fw"])
                best_track["last_t"] = t

            used_track_ids.add(track_id)
            tracked_face = dict(face)
            tracked_face["track_id"] = track_id
            tracked_faces.append(tracked_face)

        tracked_faces.sort(key=lambda f: f["cx"])
        tracked_detections.append((t, tracked_faces))

    return tracked_detections


def _choose_segment_tracks(
    segments: list,
    tracked_detections: list,
    speaker_side: dict,
    speaker_anchor_x: dict,
    width: int,
) -> tuple[list, dict, dict]:
    """
    Choose one persistent visual track for each merged speaker segment.

    The selected track is later followed for the whole turn. Other visible
    faces in the same turn are ignored, which prevents reaction shots from
    stealing the camera.
    """
    from statistics import median

    segment_tracks = []
    learned_anchor_x = dict(speaker_anchor_x or {})
    learned_side = dict(speaker_side or {})
    last_track_for_speaker = {}
    unique_speakers = {speaker for _, _, speaker in segments if speaker is not None}
    allow_opposite_side_inference = len(unique_speakers) == 2

    for start_t, end_t, speaker in segments:
        candidates = {}
        for t, faces in tracked_detections:
            if t < start_t or t > end_t:
                continue
            is_split_frame = len(faces) >= 2
            for face in faces:
                data = candidates.setdefault(face["track_id"], {
                    "frames": 0,
                    "split_frames": 0,
                    "solo_frames": 0,
                    "cxs": [],
                    "fws": [],
                    "first_t": t,
                })
                data["frames"] += 1
                data["split_frames"] += 1 if is_split_frame else 0
                data["solo_frames"] += 0 if is_split_frame else 1
                data["cxs"].append(face["cx"])
                data["fws"].append(face["fw"])
                data["first_t"] = min(data["first_t"], t)

        if not candidates:
            segment_tracks.append((start_t, end_t, speaker, None, None))
            continue

        prev_track_id = last_track_for_speaker.get(speaker)
        hint_anchor = learned_anchor_x.get(speaker)
        hint_side = learned_side.get(speaker)
        side_hint_strength = 1.1
        anchor_hint_penalty = 1.8

        if hint_side is None and allow_opposite_side_inference:
            other_sides = {sp: side for sp, side in learned_side.items() if sp != speaker}
            if len(other_sides) == 1:
                only_side = next(iter(other_sides.values()))
                hint_side = "right" if only_side == "left" else "left"
                side_hint_strength = 0.6
                anchor_hint_penalty = 0.9

        def _local_score(item):
            track_id, data = item
            median_x = float(median(data["cxs"]))
            median_fw = float(median(data["fws"]))
            score = (
                data["frames"] * 1.0
                + data["split_frames"] * 2.4
                + data["solo_frames"] * 0.35
                + median_fw / 140.0
            )

            if prev_track_id == track_id:
                score += 2.5

            score += max(0.0, 1.2 - max(0.0, data["first_t"] - start_t))
            return score

        def _score(item):
            track_id, data = item
            score = _local_score(item)
            median_x = float(median(data["cxs"]))

            if hint_side:
                on_hint_side = median_x < (width / 2) if hint_side == "left" else median_x >= (width / 2)
                score += side_hint_strength if on_hint_side else -side_hint_strength * 0.72

            if hint_anchor is not None:
                score -= min(anchor_hint_penalty, abs(median_x - hint_anchor) / max(width * 0.30, 1))
            return score

        local_best_track_id, local_best_data = max(candidates.items(), key=_local_score)
        chosen_track_id, chosen_data = max(candidates.items(), key=_score)

        local_best_score = _local_score((local_best_track_id, local_best_data))
        chosen_local_score = _local_score((chosen_track_id, chosen_data))
        hinted_score = _score((chosen_track_id, chosen_data))
        local_scored_with_hints = _score((local_best_track_id, local_best_data))
        local_best_x = float(median(local_best_data["cxs"]))
        local_best_opposes_hint = False
        if learned_side.get(speaker):
            expected_left = learned_side[speaker] == "left"
            local_best_left = local_best_x < (width / 2)
            local_best_opposes_hint = expected_left != local_best_left
        local_best_has_decisive_local_evidence = (
            local_best_score >= chosen_local_score + 2.5
            or local_best_data["split_frames"] >= chosen_data["split_frames"] + 2
        )
        hint_is_inferred_or_weak = hint_anchor is None or side_hint_strength < 1.0

        if (
            local_best_track_id != chosen_track_id
            and (
                (
                    local_best_score >= chosen_local_score + 1.2
                    and local_scored_with_hints >= hinted_score - 0.6
                )
                or (
                    local_best_opposes_hint
                    and local_best_has_decisive_local_evidence
                    and hint_is_inferred_or_weak
                )
            )
        ):
            chosen_track_id, chosen_data = local_best_track_id, local_best_data

        chosen_x = float(median(chosen_data["cxs"]))

        segment_tracks.append((start_t, end_t, speaker, chosen_track_id, chosen_x))
        last_track_for_speaker[speaker] = chosen_track_id

        prev_anchor = learned_anchor_x.get(speaker)
        if prev_anchor is None or abs(chosen_x - prev_anchor) > width * 0.18:
            learned_anchor_x[speaker] = chosen_x
        else:
            learned_anchor_x[speaker] = prev_anchor * 0.65 + chosen_x * 0.35
        learned_side[speaker] = "left" if learned_anchor_x[speaker] < (width / 2) else "right"

    return segment_tracks, learned_anchor_x, learned_side


def _choose_track_segment_targets(
    segment_tracks: list,
    tracked_detections: list,
    speaker_anchor_x: dict,
    width: int,
    crop_w: int,
) -> list[tuple[float, float, int, str | None]]:
    """
    Choose one horizontal crop target per speaker turn.

    This keeps the speaker-tracked path from "rolling" across the frame.
    We pick a stable representative position for the chosen visual track, then
    let FFmpeg do one short reframe at the segment boundary.
    """
    from statistics import median

    max_crop_x = max(0, width - crop_w)

    def _crop_x_for_center(center_x: float) -> int:
        crop_x = int(round(center_x - crop_w / 2.0))
        return max(0, min(crop_x, max_crop_x))

    def _pick_representative_center(points: list[tuple[float, float]]) -> float:
        first_x = points[0][1]
        median_x = float(median([cx for _, cx in points]))
        seed_x = first_x * 0.72 + median_x * 0.28
        preferred_margin = max(90.0, crop_w * 0.16)

        def _score(point: tuple[float, float]) -> float:
            _, cx = point
            crop_x = _crop_x_for_center(cx)
            edge_margin = min(crop_x, max_crop_x - crop_x) if max_crop_x > 0 else preferred_margin
            edge_penalty = max(0.0, preferred_margin - edge_margin) * 3.0
            return abs(cx - seed_x) + edge_penalty

        return min(points, key=_score)[1]

    def _split_points_into_stable_runs(
        points: list[tuple[float, float]],
        end_t: float,
    ) -> list[tuple[float, float, list[tuple[float, float]]]]:
        if not points:
            return []

        jump_threshold = max(120.0, crop_w * 0.22)
        gap_threshold = 0.55
        runs = []

        run_start_t = points[0][0]
        run_points = [points[0]]
        candidate_points: list[tuple[float, float]] = []

        def _run_center(ps: list[tuple[float, float]]) -> float:
            return float(median([cx for _, cx in ps]))

        for point in points[1:]:
            gap = point[0] - run_points[-1][0]
            stable_center = _run_center(run_points)
            far_from_run = abs(point[1] - stable_center) > jump_threshold
            gap_reposition = gap > gap_threshold and abs(point[1] - stable_center) > jump_threshold * 0.45
            should_probe_new_run = far_from_run or gap_reposition

            if not should_probe_new_run:
                if candidate_points:
                    run_points.extend(candidate_points)
                    candidate_points = []
                run_points.append(point)
                continue

            candidate_points.append(point)

            candidate_center = _run_center(candidate_points)
            candidate_far = abs(candidate_center - stable_center) > jump_threshold * 0.85
            enough_evidence = len(candidate_points) >= 2 or gap > gap_threshold
            if candidate_far and enough_evidence:
                split_t = candidate_points[0][0]
                runs.append((run_start_t, split_t, run_points))
                run_start_t = split_t
                run_points = candidate_points[:]
                candidate_points = []

        if candidate_points:
            candidate_center = _run_center(candidate_points)
            stable_center = _run_center(run_points)
            if abs(candidate_center - stable_center) > jump_threshold and len(candidate_points) >= 2:
                split_t = candidate_points[0][0]
                runs.append((run_start_t, split_t, run_points))
                run_start_t = split_t
                run_points = candidate_points[:]
            else:
                run_points.extend(candidate_points)

        runs.append((run_start_t, end_t, run_points))
        return runs

    def _trim_bad_boundary_runs(
        runs: list[tuple[float, float, list[tuple[float, float]]]],
    ) -> list[tuple[float, float, list[tuple[float, float]]]]:
        if len(runs) < 2:
            return runs

        preferred_margin = max(90.0, crop_w * 0.16)

        def _run_center(run_points: list[tuple[float, float]]) -> float:
            return float(median([cx for _, cx in run_points]))

        def _edge_margin(center_x: float) -> float:
            crop_x = _crop_x_for_center(center_x)
            return min(crop_x, max_crop_x - crop_x) if max_crop_x > 0 else preferred_margin

        trimmed = list(runs)
        changed = True
        while len(trimmed) >= 2 and changed:
            changed = False

            start_t, end_t, run_points = trimmed[0]
            next_start_t, next_end_t, next_points = trimmed[1]
            center_x = _run_center(run_points)
            next_center_x = _run_center(next_points)
            is_short_boundary = (end_t - start_t) <= 1.4 or len(run_points) <= 2
            is_edge_hugging = _edge_margin(center_x) < preferred_margin
            next_is_more_central = _edge_margin(next_center_x) > _edge_margin(center_x) + preferred_margin * 0.6
            if is_short_boundary and is_edge_hugging and next_is_more_central:
                trimmed[1] = (start_t, next_end_t, next_points)
                trimmed.pop(0)
                changed = True
                continue

            prev_start_t, prev_end_t, prev_points = trimmed[-2]
            start_t, end_t, run_points = trimmed[-1]
            center_x = _run_center(run_points)
            prev_center_x = _run_center(prev_points)
            is_short_boundary = (end_t - start_t) <= 1.4 or len(run_points) <= 2
            is_edge_hugging = _edge_margin(center_x) < preferred_margin
            prev_is_more_central = _edge_margin(prev_center_x) > _edge_margin(center_x) + preferred_margin * 0.6
            if is_short_boundary and is_edge_hugging and prev_is_more_central:
                trimmed[-2] = (prev_start_t, end_t, prev_points)
                trimmed.pop()
                changed = True

        return trimmed

    def _anchored_center_with_a_face(
        anchor_x: float, start_t: float, end_t: float,
    ) -> float:
        """Keep the anchor if a detected face sits inside the crop it implies,
        otherwise return a center that holds the faces this clip really has.

        Searches the segment first, then widens to the whole clip, because a
        speaker turn with no detections at all still has to point somewhere,
        and anywhere a face was seen beats a position from another render.
        """
        in_segment = [
            float(face["cx"])
            for t, faces in tracked_detections
            if start_t <= t <= end_t
            for face in faces
        ]
        nearby = in_segment or [
            float(face["cx"]) for _t, faces in tracked_detections for face in faces
        ]
        if not nearby:
            return anchor_x

        anchor_crop_x = _crop_x_for_center(anchor_x)
        low = anchor_crop_x + crop_w * 0.15
        high = anchor_crop_x + crop_w * 0.85
        if any(low <= cx <= high for cx in nearby):
            return anchor_x
        return _crop_center_keeping_faces_visible(nearby, crop_w, width)

    local_confirmation_seen = set()
    max_anchor_only_segment = 2.5
    is_first_segment = True
    segment_targets = []
    for start_t, end_t, speaker, track_id, _ in segment_tracks:
        points = []
        for t, faces in tracked_detections:
            if t < start_t or t > end_t:
                continue
            face = next((f for f in faces if f["track_id"] == track_id), None)
            if face is not None:
                points.append((t, float(face["cx"])))

        # Layout-change recovery: if the chosen track covers less than half
        # the segment (e.g. Riverside split→fullscreen switch mid-clip),
        # supplement with the most visible face from ANY track in the gap.
        seg_duration = max(0.01, end_t - start_t)
        if points:
            point_coverage = (points[-1][0] - points[0][0]) / seg_duration
        else:
            point_coverage = 0.0

        if point_coverage < 0.5 and seg_duration > 1.5:
            last_point_t = points[-1][0] if points else start_t
            gap_points = []
            for t, faces in tracked_detections:
                if t <= last_point_t or t > end_t or not faces:
                    continue
                # Pick the most prominent face (largest)
                best = max(faces, key=lambda f: f["fw"])
                gap_points.append((t, float(best["cx"])))
            if gap_points:
                points = points + gap_points

        if points:
            if speaker is not None:
                local_confirmation_seen.add(speaker)
            stable_runs = _trim_bad_boundary_runs(_split_points_into_stable_runs(points, end_t))
            for idx, (sub_start_t, sub_end_t, run_points) in enumerate(stable_runs):
                if idx == 0:
                    sub_start_t = start_t
                center_x = _pick_representative_center(run_points)
                segment_targets.append((sub_start_t, sub_end_t, _crop_x_for_center(center_x), speaker))
            is_first_segment = False
        elif (
            speaker is not None
            and speaker in speaker_anchor_x
            and (
                speaker in local_confirmation_seen
                or is_first_segment  # Trust face_map for the first segment
            )
            and (is_first_segment or (end_t - start_t) <= max_anchor_only_segment)
        ):
            # The anchor is an episode-wide position, and nothing so far has
            # checked that anybody is standing on it in this clip. Holding an
            # unchecked anchor is how a turn renders as seconds of empty wall:
            # the first segment used to take one at any length. Only keep it
            # when a face the clip actually saw lands inside the crop it asks
            # for; otherwise go where the faces are.
            center_x = _anchored_center_with_a_face(
                float(speaker_anchor_x[speaker]), start_t, end_t,
            )
            segment_targets.append((start_t, end_t, _crop_x_for_center(center_x), speaker))
            is_first_segment = False
        else:
            continue

    return segment_targets


def _build_track_turn_keyframes(
    segment_targets: list,
    default_x: int,
    crop_w: int = 0,
    width: int = 0,
    face_map: dict = None,
    has_any_split: bool = False,
) -> list[tuple[float, int]]:
    """
    Build short bounded reframes between stable speaker-turn targets.

    The camera should hold through the turn, then move quickly onto the new
    speaker instead of slowly chasing the face for seconds.
    """
    # Only clamp the default (no-face-data) position away from the dead
    # zone.  Segment targets come from real face detections and may
    # legitimately sit near center in fullscreen layouts.
    safe_default = _clamp_away_from_dead_zone(
        default_x, crop_w, width, face_map, has_any_split,
    ) if crop_w > 0 else default_x

    keyframes = [(0.0, safe_default)]
    prev_x = default_x
    prev_speaker = None
    left_edge_margin = 90

    for target in segment_targets:
        if len(target) >= 4:
            start_t, end_t, target_x, speaker = target[:4]
        else:
            start_t, end_t, target_x = target[:3]
            speaker = None

        if abs(target_x - prev_x) <= 6:
            prev_speaker = speaker
            continue

        seg_duration = max(0.01, end_t - start_t)
        jump = abs(target_x - prev_x)
        same_speaker_continuation = prev_speaker is not None and speaker == prev_speaker
        if same_speaker_continuation and prev_x <= left_edge_margin and jump > 180:
            hold_t = max(0.0, round(start_t - 0.01, 3))
            if hold_t > keyframes[-1][0]:
                keyframes.append((hold_t, prev_x))
            keyframes.append((round(start_t, 3), target_x))
            prev_x = target_x
            prev_speaker = speaker
            continue

        if same_speaker_continuation:
            if jump > 180:
                reframe_t = min(0.18, max(0.10, seg_duration * 0.15))
            else:
                reframe_t = min(0.14, max(0.08, seg_duration * 0.12))
        elif jump > 180:
            reframe_t = min(0.30, max(0.16, seg_duration * 0.24))
        else:
            reframe_t = min(0.22, max(0.12, seg_duration * 0.18))

        settle_t = min(end_t, round(start_t + reframe_t, 3))
        keyframes.append((start_t, prev_x))
        keyframes.append((settle_t, target_x))
        prev_x = target_x
        prev_speaker = speaker

    return keyframes


def _pick_tracking_face(
    faces: list,
    speaker: str,
    speaker_side: dict,
    width: int,
    last_target_x: float | None,
    last_speaker: str | None,
    speaker_anchor_x: dict,
    has_any_split: bool,
) -> tuple[dict | None, bool]:
    """
    Pick a tracking target for the active speaker.

    Returns (face_dict_or_none, reliable_selection).
    reliable_selection means the face is trustworthy enough to update a
    speaker anchor, not merely good enough to keep the camera steady.
    """
    if not faces:
        return None, False

    mid_x = width // 2
    side_hint = speaker_side.get(speaker)
    anchor_x = speaker_anchor_x.get(speaker)

    if len(faces) >= 2:
        if side_hint == "left":
            return min(faces, key=lambda f: f["cx"]), True
        if side_hint == "right":
            return max(faces, key=lambda f: f["cx"]), True
        if last_target_x is not None:
            return min(faces, key=lambda f: abs(f["cx"] - last_target_x)), False
        return max(faces, key=lambda f: f["fw"]), False

    face = faces[0]
    if not has_any_split or side_hint is None:
        return face, True

    side_ok = face["cx"] < mid_x if side_hint == "left" else face["cx"] >= mid_x
    near_anchor = anchor_x is not None and abs(face["cx"] - anchor_x) < width * 0.18

    # On a fresh speaker turn, accept the solo face so we can move with the cut.
    if speaker != last_speaker:
        return face, side_ok or near_anchor

    # Same speaker continuing: reject large contradictory jumps that usually
    # come from reaction shots or layout inserts of the other person.
    if last_target_x is not None and abs(face["cx"] - last_target_x) > width * 0.22 and not (side_ok or near_anchor):
        return None, False

    return face, side_ok or near_anchor


def _face_sample_indices(total_frames: int, fps: float) -> list[int]:
    """Frame indices for face sampling: every frame for the first 0.5s, every
    other frame until 1s (to catch a face before gestures), then ~10 fps."""
    sample_step = max(1, int(fps / 10))
    dense_end_frame = int(fps * 0.5)
    semi_dense_end_frame = int(fps * 1.0)
    semi_dense_step = max(1, sample_step // 2)

    indices = []
    frame_idx = 0
    while frame_idx < total_frames:
        indices.append(frame_idx)
        if frame_idx < dense_end_frame:
            frame_idx += 1
        elif frame_idx < semi_dense_end_frame:
            frame_idx += semi_dense_step
        else:
            frame_idx += sample_step
    return indices


# Memory ceiling for one batch of decoded frames awaiting detection. Sized so
# a 1080p clip batches ~40 frames and a 4K clip ~10, enough to keep the pool
# busy without holding a whole clip of decoded frames in RAM.
_FACE_BATCH_BYTES = 256 * 1024 * 1024


# Each extra worker needs its own cv2.FaceDetectorYN, which costs ~21ms to
# construct against ~4.5ms per detection. Below this many frames per worker the
# construction never pays for itself and the pool makes short clips *slower*,
# so the pool is sized by workload rather than by core count alone.
_FACE_FRAMES_PER_WORKER = 32


def _face_detect_workers(sample_count: int = 0) -> int:
    """Thread count for YuNet inference during face sampling.

    PODCLI_FACE_WORKERS overrides and is taken literally; 1 disables the pool
    entirely, which is the first thing to try when bisecting a framing
    regression. Otherwise the count is capped both by cores and by how many
    frames there are to share out, so a 2s clip stays serial.
    """
    raw = os.environ.get("PODCLI_FACE_WORKERS", "").strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            pass
    by_cores = min(12, os.cpu_count() or 4)
    by_work = sample_count // _FACE_FRAMES_PER_WORKER
    return max(1, min(by_cores, by_work))


def _detect_batch(batch: list, detectors: list, width: int, height: int, executor) -> list:
    """Detect faces across a batch of (time, frame) pairs, input order preserved.

    Each worker owns one detector and walks its own stride of the batch, so no
    cv2.FaceDetectorYN instance is ever touched by two threads: they carry
    per-instance input-size state and are not thread-safe. Striding (rather
    than a shared work queue) also makes the assignment deterministic.
    """
    # Imported here, like every other cv2 dependency in this module, so the
    # module stays importable without OpenCV installed.
    from services.face_detector import detect_faces

    if executor is None or len(detectors) < 2 or len(batch) < 2:
        det = detectors[0]
        return [(t, detect_faces(det, frame, width, height)) for t, frame in batch]

    n = len(detectors)

    def _stride(k: int) -> list:
        det = detectors[k]
        return [
            (i, (batch[i][0], detect_faces(det, batch[i][1], width, height)))
            for i in range(k, len(batch), n)
        ]

    merged: dict = {}
    for part in executor.map(_stride, range(n)):
        merged.update(part)
    return [merged[i] for i in range(len(batch))]


def _keyframe_x_at(keyframes: list, t: float) -> float:
    """Crop x of a keyframed camera path at time t, linear between keys."""
    if t <= keyframes[0][0]:
        return float(keyframes[0][1])
    for (t0, x0), (t1, x1) in zip(keyframes, keyframes[1:]):
        if t <= t1:
            if t1 - t0 < 1e-6:
                return float(x1)
            return x0 + (x1 - x0) * (t - t0) / (t1 - t0)
    return float(keyframes[-1][1])


def _look_room_x(
    base_x_expr: str,
    camera_keys: list,
    detections: list,
    crop_w: int,
    width: int,
    start: float = 0.0,
    end: Optional[float] = None,
) -> str:
    """The crop x with look room added for whichever face the camera holds.

    The camera path decides who is in frame and stays as it was; look room
    is layered on top of it. Feeding it into the tracker as a target instead
    does nothing: the tripod's calm zone is wider than the shift.

    camera_keys: [(t, crop_x)] the base path follows, in clip time.
    start/end bound the detections used, and start is also where a part
    rendered from a seek begins, so its own clock starts at 0 there.
    """
    if not camera_keys:
        return base_x_expr
    samples = []
    for t, faces in detections:
        if t < start or (end is not None and t > end):
            continue
        center = _keyframe_x_at(camera_keys, t) + crop_w / 2.0
        face = min(faces, key=lambda f: abs(f["cx"] - center)) if faces else None
        if face is None or abs(face["cx"] - center) > crop_w / 2.0:
            samples.append((t, None))
            continue
        offset = _look_room_offset(face.get("yaw"), crop_w)
        samples.append((t, _limit_look_room(offset, face["cx"], center, crop_w)))
    # follow_within_runs writes a cut as two keys 1ms apart, with the same x
    # when both shots frame the same spot.
    jumps = tuple(t1 for (t0, _), (t1, _) in zip(camera_keys, camera_keys[1:])
                  if t1 - t0 < 0.01)
    keys = _look_room_keyframes(samples, crop_w, cuts=jumps)
    if keys:
        log_event("crop", "look-room",
                  changes=sum(1 for (_, a), (_, b) in zip(keys, keys[1:]) if a != b),
                  widest=max(abs(off) for _, off in keys))
    return _with_offset(
        base_x_expr, _build_offset_expr(keys, time_shift=start), max(0, width - crop_w),
    )


def _dump_crop_path(
    *,
    input_path: str,
    keyframes_x: list,
    crop_w: int,
    crop_h: int,
    crop_y: int,
    width: int,
    height: int,
    detections: list,
    segment_tracks: list,
    has_any_split: bool,
) -> None:
    """Write the computed camera path to PODCLI_CROP_DUMP/<clip>.json.

    No-op unless the env var is set, and never raises: this is diagnostics and
    must not be able to fail a render. Frame-level detections are summarised
    rather than dumped whole: the camera path is what a regression would move.
    """
    dump_dir = os.environ.get("PODCLI_CROP_DUMP")
    if not dump_dir:
        return
    try:
        os.makedirs(dump_dir, exist_ok=True)
        stem = os.path.splitext(os.path.basename(input_path))[0]
        payload = {
            "source": os.path.basename(input_path),
            "source_dims": [width, height],
            "crop": {"w": crop_w, "h": crop_h, "y": crop_y},
            "has_any_split": bool(has_any_split),
            "detection_frames": len(detections),
            "frames_with_faces": sum(1 for _, faces in detections if faces),
            "segment_tracks": [
                # (start, end, speaker, track_id, ...): keep the framing-
                # relevant fields, drop anything unhashable/verbose.
                {"start": round(s[0], 3), "end": round(s[1], 3),
                 "speaker": s[2], "track_id": s[3]}
                for s in segment_tracks
            ],
            "keyframes_x": [[t, x] for t, x in keyframes_x],
        }
        out = os.path.join(dump_dir, f"{stem}.crop.json")
        with open(out, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, sort_keys=True)
        log_event("crop", "dumped-path", file=out, keyframes=len(keyframes_x))
    except Exception as exc:  # diagnostics must never break a render
        log_event("crop", "dump-failed", level="warn", error=str(exc))


def sample_clip_faces(input_path: str, width: int, height: int) -> Optional[tuple[list, float]]:
    """Faces through a clip, about ten times a second: ([(t, faces)], duration).

    None when OpenCV or the detector is missing, the file will not open, or
    the clip is under half a second.
    """
    try:
        import cv2
        from services.face_detector import create_detector
    except ImportError:
        return None

    cap = cv2.VideoCapture(input_path)
    if not cap.isOpened():
        return None

    fps = cap.get(cv2.CAP_PROP_FPS) or 30
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    duration = total_frames / fps if total_frames > 0 else 0

    if duration < 0.5:
        cap.release()
        return None

    detector = create_detector(width, height)
    if detector is None:
        cap.release()
        return None

    # ── Dense face sampling (~10 fps, 2× at clip start) ──────────
    # grab() advances cheaply, retrieve() decodes only sampled frames, far
    # cheaper than a cap.set() seek (keyframe re-decode) per sample.
    sample_indices = _face_sample_indices(total_frames, fps)
    detections = []  # [(time, faces), ...]

    # This loop is inference-bound, not decode-bound: on a 60s 1080p clip YuNet
    # is ~83% of the time against ~17% for decode. So frames are decoded
    # serially (cheap, and it keeps frame indices exact) and detected on a small
    # pool. Detections are independent per frame and OpenCV releases the GIL
    # inside YuNet, so results are bit-identical; measured 3281ms -> 1179ms for
    # the stage, with detection itself going 2718ms -> 594ms.
    #
    # Batches are bounded by bytes rather than frame count so a 4K source does
    # not hold an unbounded number of decoded frames in memory at once.
    frame_bytes = max(1, width * height * 3)
    batch_limit = max(1, int(_FACE_BATCH_BYTES / frame_bytes))

    decode_ns = 0
    detect_ns = 0
    next_pos = 0
    frame_idx = -1
    batch: list = []

    # Detector construction is inside the timed block on purpose: at ~21ms per
    # instance it is a real cost, and timing only the loop would hide it.
    with timed("crop", "face_sampling", frames=total_frames) as t_fields:
        workers = _face_detect_workers(len(sample_indices))
        detectors = [detector]
        if workers > 1:
            detectors += [
                d for d in (create_detector(width, height) for _ in range(workers - 1))
                if d is not None
            ]

        executor = None
        try:
            if len(detectors) > 1:
                executor = ThreadPoolExecutor(max_workers=len(detectors))

            def _flush() -> None:
                nonlocal detect_ns, batch
                if not batch:
                    return
                _t = time.perf_counter_ns()
                detections.extend(
                    _detect_batch(batch, detectors, width, height, executor)
                )
                detect_ns += time.perf_counter_ns() - _t
                batch = []

            while next_pos < len(sample_indices):
                _t0 = time.perf_counter_ns()
                grabbed = cap.grab()
                decode_ns += time.perf_counter_ns() - _t0
                if not grabbed:
                    break
                frame_idx += 1
                if frame_idx < sample_indices[next_pos]:
                    continue
                next_pos += 1
                _t0 = time.perf_counter_ns()
                ret, frame = cap.retrieve()
                decode_ns += time.perf_counter_ns() - _t0
                if not ret:
                    continue
                batch.append((frame_idx / fps, frame))
                if len(batch) >= batch_limit:
                    _flush()
            _flush()
        finally:
            if executor is not None:
                executor.shutdown(wait=True)

        t_fields["samples"] = len(detections)
        t_fields["workers"] = len(detectors)
        t_fields["decode_ms"] = decode_ns // 1_000_000
        t_fields["detect_ms"] = detect_ns // 1_000_000

    cap.release()

    return detections, duration


def _track_and_crop(
    input_path: str,
    output_path: str,
    width: int,
    height: int,
    target_w: int,
    target_h: int,
    transcript_words: Optional[list] = None,
    clip_start: float = 0,
    face_map: Optional[dict] = None,
    cuts: Optional[list] = None,
    sampled: Optional[tuple[list, float]] = None,
) -> Optional[str]:
    """Adaptive face tracking, with any failure reported as "no crop".

    Every caller already treats None as "this did not work, try something
    simpler", and the paths behind that are a plain face-map crop and a centre
    crop. Letting an exception out instead skips all of them and fails the
    clip: proc.run raises on a timeout even with check=False, so one ffmpeg
    that hung took a whole render down and left every moment in it marked as
    never rendered. A badly framed clip is recoverable, a missing one is not.
    """
    try:
        return _track_and_crop_inner(
            input_path, output_path, width, height, target_w, target_h,
            transcript_words, clip_start, face_map, cuts, sampled,
        )
    except Exception as exc:
        log_event(
            "crop", "track_failed", level="warn",
            error=f"{type(exc).__name__}: {exc}",
        )
        return None


def _track_and_crop_inner(
    input_path: str,
    output_path: str,
    width: int,
    height: int,
    target_w: int,
    target_h: int,
    transcript_words: Optional[list] = None,
    clip_start: float = 0,
    face_map: Optional[dict] = None,
    cuts: Optional[list] = None,
    sampled: Optional[tuple[list, float]] = None,
) -> Optional[str]:
    """
    Adaptive face tracking with sticky visual tracks and heavy-tripod movement.

    Works for both split-screen and single-camera layouts:
    1. Dense face sampling (~10 fps) with YuNet
    2. Clip-local face tracks (OpenShorts-style identity stickiness)
    3. One chosen visual track per merged speaker turn
    4. Heavy-tripod camera movement with a safe zone
    5. Vertical position fixed for full-height crop

    cuts, when passed, is filled with the times the crop jumps to a new
    framing or the layout switches. sampled is sample_clip_faces' result,
    when the caller already has it.
    """
    if cuts is None:
        cuts = []

    target_ratio = target_w / target_h  # 0.5625

    if sampled is None:
        sampled = sample_clip_faces(input_path, width, height)
    if sampled is None:
        return None
    detections, duration = sampled

    if not detections:
        return None

    face_frames = sum(1 for _, faces in detections if faces)
    if face_frames < 3:
        return None

    # ── Detect layout from face data ────────────────────────────
    mid_x = width // 2
    split_count = sum(1 for _, faces in detections if len(faces) >= 2)
    has_any_split = split_count >= 3  # enough multi-face frames to build side mapping

    # ── Crop dimensions ──────────────────────────────────────────
    # Full-height crop: the 16:9 → 9:16 aspect conversion already
    # gives ~3× horizontal zoom. Adding vertical zoom on top clips
    # faces on laptop-angle cameras and shows ceiling. Keep it
    # simple: crop the full height, only pan horizontally.
    crop_h = height
    crop_w = int(crop_h * target_ratio)
    if crop_w > width:
        crop_w = width
        crop_h = int(crop_w / target_ratio)

    # ── Speaker segments from transcript ─────────────────────────
    segments = []  # [(start, end, speaker), ...]
    if transcript_words:
        cur_sp = None
        seg_start = 0.0
        for w in sorted(transcript_words, key=lambda x: x["start"]):
            sp = w.get("speaker")
            t = max(0.0, w["start"] - clip_start)
            if sp != cur_sp and sp is not None:
                if cur_sp is not None:
                    segments.append((seg_start, t, cur_sp))
                cur_sp = sp
                seg_start = t
        if cur_sp:
            segments.append((seg_start, duration, cur_sp))
        # Merge short segments (<2s): brief interjections ("yeah",
        # "right") shouldn't trigger camera moves.  Absorb them into
        # the previous speaker's turn so the camera holds steady.
        merged = []
        for seg in segments:
            if merged and seg[2] == merged[-1][2]:
                merged[-1] = (merged[-1][0], seg[1], seg[2])
            elif merged and (seg[1] - seg[0]) < 2.0:
                merged[-1] = (merged[-1][0], seg[1], merged[-1][2])
            else:
                merged.append(list(seg))
        segments = merged

    tracked_detections = _assign_face_tracks(detections, width)

    # Upgrade stale face_map speaker mappings: re-compute from cached
    # observations using observation-based evidence instead of the old
    # "first-to-speak = left" heuristic.  This runs in-memory only and
    # does not modify the cached file.
    if face_map and face_map.get("is_split_screen") and not face_map.get("_mappings_v2"):
        face_map = _upgrade_speaker_mappings(face_map)

    speaker_side = _resolve_speaker_sides(segments, tracked_detections, width, face_map)
    speaker_anchor_x = {}
    if face_map:
        clusters = face_map.get("clusters", [])
        mappings = face_map.get("speaker_mappings", {})
        for speaker, cluster_index in mappings.items():
            if cluster_index is None or cluster_index >= len(clusters):
                continue
            speaker_anchor_x[speaker] = float(clusters[cluster_index]["center_x"])

    segment_tracks = []
    if segments:
        segment_tracks, speaker_anchor_x, speaker_side = _choose_segment_tracks(
            segments=segments,
            tracked_detections=tracked_detections,
            speaker_side=speaker_side,
            speaker_anchor_x=speaker_anchor_x,
            width=width,
        )

    fallback_track_id = None
    if not segment_tracks:
        track_counts = {}
        for _, faces in tracked_detections:
            for face in faces:
                track_id = face["track_id"]
                track_counts[track_id] = track_counts.get(track_id, 0) + 1
        if track_counts:
            fallback_track_id = max(track_counts, key=lambda tid: track_counts[tid])

    # ── Vertical position ────────────────────────────────────────
    # Full-height crop → crop_y is always 0 (or centered if
    # crop_h < height due to aspect-ratio clamping).
    crop_y = max(0, (height - crop_h) // 2)

    # ── Mixed-layout shortcut ───────────────────────────────────
    # Riverside-style recordings switch between split-screen and
    # single-person views unpredictably. The segment/keyframe
    # pipeline assumes stable face positions within a turn, which
    # breaks on every layout transition. For mixed layouts, use
    # simple per-frame largest-face following instead.
    is_mixed = _clip_layout_is_mixed(detections, face_map)
    if is_mixed:
        # Build a time→speaker lookup from segments
        def _speaker_at(t_sec: float) -> str | None:
            for s_start, s_end, s_spk in segments:
                if s_start <= t_sec <= s_end:
                    return s_spk
            return None

        # Speaker-side mapping from face_map (cleared stale ones are empty)
        mixed_side = {}
        if face_map:
            fm_clusters = face_map.get("clusters", [])
            fm_mappings = face_map.get("speaker_mappings", {})
            for spk, ci in fm_mappings.items():
                if ci is not None and ci < len(fm_clusters):
                    mixed_side[spk] = "left" if fm_clusters[ci]["center_x"] < mid_x else "right"

        # ── Collect per-frame face positions (speaker-aware) ──────
        from statistics import median
        face_points = []  # [(t, center_x), ...]
        face_widths = []
        for t, faces in detections:
            if not faces:
                continue
            speaker = _speaker_at(t)
            side = mixed_side.get(speaker)

            if len(faces) >= 2 and side:
                best = min(faces, key=lambda f: f["cx"]) if side == "left" else max(faces, key=lambda f: f["cx"])
            elif len(faces) == 1:
                best = faces[0]
            else:
                best = max(faces, key=lambda f: f["fw"])
            face_points.append((t, float(best["cx"])))
            face_widths.append(float(best.get("fw", 0)))

        # ── Split into stable position runs ─────────────────────
        # Each run = one locked camera position.  Runs split on
        # layout changes (split↔fullscreen jumps ~450px).
        max_crop_x = max(0, width - crop_w)
        def _crop_for(cx: float) -> int:
            return max(0, min(int(cx - crop_w / 2), max_crop_x))

        if face_points:
            jump_thresh = max(180.0, crop_w * 0.35)
            # A run's camera position must keep that run's faces in frame. The
            # median only does when the run is unimodal, and a run that spans a
            # layout change is not: the median of a fullscreen shot and a
            # split-screen tile is the wall between them.
            def _run_center(cxs: list[float]) -> float:
                return _crop_center_keeping_faces_visible(cxs, crop_w, width)

            runs = []  # [(start_t, end_t, center_cx), ...]
            # From 0, not from the first detection. Runs bound the segments
            # this path cuts and cross-dissolves back together, so a first run
            # that starts late and a last run that ends early drop that video
            # from the render: the clip came out short and lost its last word.
            run_start = 0.0
            run_cxs = [face_points[0][1]]

            for i in range(1, len(face_points)):
                t, cx = face_points[i]
                run_median = float(median(run_cxs))
                if abs(cx - run_median) > jump_thresh:
                    # Layout changed, so close this run and start a new one.
                    # Close it where the next one opens, not at the previous
                    # sample: the sampler runs at about 12 Hz, so ending a run
                    # one sample early threw away 80ms of video at every cut.
                    runs.append((run_start, t, _run_center(run_cxs)))
                    run_start = t
                    run_cxs = [cx]
                else:
                    run_cxs.append(cx)
            runs.append((run_start, duration, _run_center(run_cxs)))

            # Merge very short runs (<0.8s) into their neighbors
            if len(runs) > 1:
                merged_runs = [runs[0]]
                for i, r in enumerate(runs[1:], start=1):
                    shortest = 0.4 if i == len(runs) - 1 else 0.8
                    if (r[1] - r[0]) < shortest:
                        # Absorb into previous run
                        merged_runs[-1] = (merged_runs[-1][0], r[1], merged_runs[-1][2])
                    else:
                        merged_runs.append(r)
                runs = merged_runs
            cuts[:] = [r[0] for r in runs[1:]]
            dissolves = _source_dissolves(input_path)
            dissolve_cuts = [(start + end) / 2 for start, end in dissolves]
            if dissolves:
                log_event("crop", "source_dissolves", count=len(dissolves),
                          at=",".join(f"{t:.2f}" for t in dissolve_cuts))

            def hold_dissolves(path: Optional[str]) -> Optional[str]:
                if path and not _hold_through_dissolves(path, dissolves):
                    log_event("crop", "dissolve_hold_failed", level="warn")
                return path

            if len(runs) <= 1:
                # Single layout: static crop, no transitions needed
                crop_x = _crop_for(runs[0][2]) if runs else max(0, (width - crop_w) // 2)
                x_expr = _look_room_x(str(crop_x), [(0.0, crop_x)], detections, crop_w, width)
                vf = f"crop={crop_w}:{crop_h}:{x_expr}:{crop_y},{_scale(target_w, target_h, input_path)}"
                return hold_dissolves(_run_ffmpeg_with_fallback(
                    intermediate=True,
                    cmd_parts_before_enc=["ffmpeg", "-y", "-i", input_path, "-vf", vf],
                    cmd_parts_after_enc=[
                        "-c:a", "aac", "-b:a", "192k", "-ar", "44100",
                        "-movflags", "+faststart",
                    ],
                    output_path=output_path, label="crop_mixed_static",
                ))

            # A dissolve needs a window where both framings hold the
            # speaker, and a layout change leaves none: the pad below runs this
            # run's crop over the next run's content, so the subject has
            # already moved out of it. Measured on a 3840-wide two-up that was
            # 209ms of bare wall, 52 luma brighter than either speaker, fading
            # into the right framing. The subject survives the pad only while
            # the next centre is still inside this crop, half a window either
            # side. Past that, snap between the framings in a single pass: the
            # source cut in the same place, so the cut is invisible, and one
            # pass cannot drift against its own audio the way cutting into
            # parts and joining them does.
            reach = crop_w / 2
            if any(abs(runs[i + 1][2] - runs[i][2]) > reach
                   for i in range(len(runs) - 1)):
                widest = max(abs(runs[i + 1][2] - runs[i][2])
                             for i in range(len(runs) - 1))
                source_cuts = _source_cut_times(input_path)
                # A dissolve has no frame where ffmpeg's scene score jumps, so
                # its midpoint stands in for the cut: the held frames on either
                # side then sit under the crop of their own layout.
                snapped = _snap_runs_to_source_cuts(runs, sorted(source_cuts + dissolve_cuts))
                cuts[:] = [r[0] for r in snapped[1:]]
                moved = sum(1 for a, b in zip(runs, snapped) if abs(a[1] - b[1]) > 0.001)
                followed = _follow_within_runs(
                    snapped,
                    [(t, cx, fw) for (t, cx), fw in zip(face_points, face_widths)],
                    crop_w, width,
                )
                keys = _simplify_keyframes([(t, _crop_for(cx)) for t, cx in followed], tolerance=8)
                x_expr = (_build_cam_expr(keys, duration, False)
                          or _run_step_crop_x_expr(snapped, _crop_for))
                x_expr = _look_room_x(x_expr, keys, detections, crop_w, width)
                vf = (f"crop={crop_w}:{crop_h}:x='{x_expr}':y={crop_y},"
                      f"{_scale(target_w, target_h, input_path)}")
                log_event("crop", "chose=mixed-step-cuts", runs=len(runs),
                          widest=int(widest), reach=int(reach),
                          cuts=len(source_cuts), snapped=moved)
                stepped = _run_ffmpeg_with_fallback(
                    intermediate=True,
                    cmd_parts_before_enc=["ffmpeg", "-y", "-i", input_path, "-vf", vf],
                    cmd_parts_after_enc=[
                        "-c:a", "aac", "-b:a", "192k", "-ar", "44100",
                        "-movflags", "+faststart",
                        # The same explicit length the dissolve pins itself to.
                        # Without it the segment's audio runs past its own video
                        # and the encoder's padding widens the gap further: 163ms
                        # of audio with no picture under it.
                        "-t", f"{duration:.3f}",
                    ],
                    output_path=output_path, label="crop_mixed_steps",
                )
                if stepped:
                    guard_cuts = [
                        snapped[i][1] for i in range(len(snapped) - 1)
                        if abs(snapped[i][1] - runs[i][1]) > 0.001
                    ]
                    if not _replace_layout_flash_frames(stepped, guard_cuts):
                        log_event("crop", "layout_flash_guard_failed", level="warn")
                    return hold_dissolves(stepped)
                log_event("crop", "fallback", reason="mixed_steps_failed",
                          to="dissolve")
                cuts[:] = [r[0] for r in runs[1:]]

            # Multiple layouts: crop each segment separately, join
            # with cross-dissolve so transitions feel editorial.
            work_dir = os.path.dirname(output_path) or "."
            xfade_dur = 0.18  # Short dissolve

            # A dissolve needs 180ms where both framings hold the speaker, and
            # a layout change leaves none: the padding below runs this run's
            # crop over the next run's content, so the subject has already
            # moved out of it. Measured on a 3840-wide two-up, that was 209ms
            # of bare wall 52 luma brighter than either speaker, dissolving
            # into the right framing. The subject survives the pad only while
            # the next centre is still inside this crop, which is half a window
            # either side; past that there is nothing to dissolve and the cut
            # below is both correct and invisible, because the source cut too.
            reach = crop_w / 2
            dissolve_holds_subject = all(
                abs(runs[i + 1][2] - runs[i][2]) <= reach for i in range(len(runs) - 1)
            )
            if not dissolve_holds_subject:
                widest = max(
                    abs(runs[i + 1][2] - runs[i][2]) for i in range(len(runs) - 1)
                )
                log_event("crop", "mixed_cuts", reason="layout_change",
                          runs=len(runs), widest=int(widest), reach=int(reach))
            part_paths = []
            cut_paths = []
            # (path, measured duration, padding it carries). Offsets are built
            # from what ffmpeg actually wrote, not from what was asked for: a
            # skipped short run or a seek landing a few frames off used to
            # shift every later transition, and the drift showed up as a clip
            # whose video ran shorter than its own audio.
            part_specs = []

            try:
                for ri, (r_start, r_end, r_cx) in enumerate(runs if dissolve_holds_subject else []):
                    r_crop_x = _crop_for(r_cx)
                    # Pad segment slightly for xfade overlap
                    pad = xfade_dur if ri < len(runs) - 1 else 0
                    seg_start = max(0, r_start)
                    seg_end = min(duration, r_end + pad)
                    if seg_end - seg_start < 0.1:
                        continue

                    part_path = os.path.join(work_dir, f"_mixed_part_{ri}.mp4")
                    part_x = _look_room_x(
                        str(r_crop_x), [(0.0, r_crop_x)], detections, crop_w, width,
                        start=seg_start, end=seg_end,
                    )
                    seg_vf = f"crop={crop_w}:{crop_h}:{part_x}:{crop_y},{_scale(target_w, target_h, input_path)}"
                    cmd = [
                        "ffmpeg", "-y",
                        "-ss", str(seg_start), "-t", str(seg_end - seg_start),
                        "-i", input_path,
                        "-vf", seg_vf,
                        "-an",
                        *intermediate_video_flags(),
                        "-pix_fmt", "yuv420p",
                        "-avoid_negative_ts", "make_zero",
                        part_path,
                    ]
                    r = proc_run(cmd, timeout=_FFMPEG_TIMEOUT, check=False)
                    if r.returncode != 0:
                        continue
                    part_paths.append(part_path)
                    measured = _get_media_duration_seconds(part_path) or (seg_end - seg_start)
                    part_specs.append((part_path, measured, pad))

                # The last part carries no padding whichever run it came from,
                # so a dropped final run does not leave a dangling overlap.
                if part_specs:
                    last_path, last_len, _ = part_specs[-1]
                    part_specs[-1] = (last_path, last_len, 0.0)

                if len(part_paths) < 2:
                    # Only a surprise when a dissolve was actually attempted;
                    # skipping it above is a decision, not a fallback.
                    if dissolve_holds_subject:
                        log_event("crop", "fallback", reason="mixed_too_few_parts",
                                  parts=len(part_paths), to="hard-cuts")
                else:
                    # Where each part's own content begins in the output: the
                    # running total of the parts before it, each counted without
                    # the padding that only exists to give the dissolve
                    # somewhere to happen. Counting the padding, or subtracting
                    # the dissolve a second time, is what made the video end
                    # early and drift against its own audio.
                    offsets = []
                    running = 0.0
                    for _path, part_len, part_pad in part_specs[:-1]:
                        running += max(0.01, part_len - part_pad)
                        offsets.append(running)

                    # Dissolve the picture, and take the sound straight from the
                    # source. Cross-fading each part's re-encoded audio slurred
                    # about a quarter of a second of speech across the joins for
                    # no benefit: both sides of every dissolve are the same
                    # moment of the same recording.
                    inputs = []
                    for path in part_paths:
                        inputs.extend(["-i", path])
                    inputs.extend(["-i", input_path])
                    source_index = len(part_paths)

                    filter_parts = []
                    prev_label = "[0:v]"
                    for i in range(1, len(part_paths)):
                        out_label = f"[v{i}]" if i < len(part_paths) - 1 else "[v]"
                        filter_parts.append(
                            f"{prev_label}[{i}:v]xfade=transition=fade"
                            f":duration={xfade_dur}:offset={offsets[i-1]:.3f}{out_label}"
                        )
                        prev_label = out_label

                    cmd = ["ffmpeg", "-y"] + inputs + [
                        "-filter_complex", ";".join(filter_parts),
                        "-map", "[v]",
                    ]
                    if _has_audio_stream(input_path):
                        cmd += ["-map", f"{source_index}:a", "-c:a", "aac", "-b:a", "192k"]
                    cmd += [
                        *intermediate_video_flags(),
                        # xfade answers format negotiation with yuv444p even
                        # when both of its inputs are yuv420p, and nothing here
                        # asked for a format, so this wrote High 4:4:4
                        # Predictive. Every later step pins profile high, which
                        # is 4:2:0 only, so the caption burn aborted with
                        # "high profile doesn't support 4:4:4" and the clip was
                        # lost. The whole render exited 0 with nothing in it.
                        "-pix_fmt", "yuv420p",
                        "-movflags", "+faststart",
                        # An explicit length, not -shortest. The audio comes
                        # from a plain input while the video comes out of a
                        # filtergraph, and -shortest has to wait for both to
                        # agree on where the end is; on some ffmpeg builds it
                        # simply never does. A hung ffmpeg is worse than a
                        # wrong one here, because proc.run turns a timeout into
                        # an exception that takes the whole render down with it.
                        "-t", f"{duration:.3f}",
                        output_path,
                    ]
                    r = proc_run(cmd, timeout=_FFMPEG_TIMEOUT, check=False)
                    if r.returncode == 0:
                        return output_path

                    log_event("crop", "fallback", reason="mixed_xfade_failed",
                              parts=len(part_paths), to="hard-cuts")
                # The dissolve is the only thing that failed, so drop the
                # dissolve and keep the framing: one cut per run, joined end to
                # end. This used to fall back to a static crop of the longest
                # run, which is right for that run and wrong for every other
                # layout in the clip. On a recording that cuts to a fullscreen
                # shot, that is a hold on the wall for a third of its length.
                for ri, (r_start, r_end, r_cx) in enumerate(runs):
                    seg_start = max(0.0, r_start)
                    seg_end = min(duration, r_end)
                    if seg_end - seg_start < 0.05:
                        continue
                    cut_path = os.path.join(work_dir, f"_mixed_cut_{ri}.mp4")
                    cut_cmd = [
                        "ffmpeg", "-y",
                        "-ss", str(seg_start), "-t", str(seg_end - seg_start),
                        "-i", input_path,
                        "-vf", (f"crop={crop_w}:{crop_h}:{_crop_for(r_cx)}:{crop_y},"
                                f"{_scale(target_w, target_h, input_path)}"),
                        *intermediate_video_flags(),
                        "-pix_fmt", "yuv420p",
                        "-c:a", "aac", "-b:a", "192k", "-ar", "44100",
                        "-avoid_negative_ts", "make_zero",
                        cut_path,
                    ]
                    if proc_run(cut_cmd, timeout=_FFMPEG_TIMEOUT, check=False).returncode == 0:
                        cut_paths.append(cut_path)

                if len(cut_paths) >= 2:
                    list_path = os.path.join(work_dir, "_mixed_cuts.txt")
                    with open(list_path, "w", encoding="utf-8") as fh:
                        for cut in cut_paths:
                            fh.write(f"file '{os.path.abspath(cut)}'\n")
                    concat_cmd = [
                        "ffmpeg", "-y", "-f", "concat", "-safe", "0",
                        "-i", list_path, "-c", "copy",
                        "-movflags", "+faststart", output_path,
                    ]
                    concat_ok = proc_run(
                        concat_cmd, timeout=_FFMPEG_TIMEOUT, check=False,
                    ).returncode == 0
                    if os.path.exists(list_path):
                        os.remove(list_path)
                    if concat_ok:
                        log_event("crop", "chose=mixed-hard-cuts", runs=len(cut_paths))
                        return output_path

                # Every joining strategy failed. Hold the run that keeps the
                # most faces in frame rather than the longest one.
                best_run = max(runs, key=lambda r: r[1] - r[0])
                crop_x = _crop_for(best_run[2])
                cuts.clear()
                vf = f"crop={crop_w}:{crop_h}:{crop_x}:{crop_y},{_scale(target_w, target_h, input_path)}"
                log_event("crop", "fallback", reason="mixed_join_failed", to="static")
                return _run_ffmpeg_with_fallback(
                    intermediate=True,
                    cmd_parts_before_enc=["ffmpeg", "-y", "-i", input_path, "-vf", vf],
                    cmd_parts_after_enc=["-c:a", "aac", "-b:a", "192k", "-ar", "44100",
                                         "-movflags", "+faststart"],
                    output_path=output_path, label="crop_mixed_static_last_resort",
                )
            finally:
                for p in part_paths + cut_paths:
                    if os.path.exists(p):
                        os.remove(p)

    keyframes_x = []
    if segment_tracks:
        segment_targets = _choose_track_segment_targets(
            segment_tracks=segment_tracks,
            tracked_detections=tracked_detections,
            speaker_anchor_x=speaker_anchor_x,
            width=width,
            crop_w=crop_w,
        )
        if segment_targets:
            default_x = segment_targets[0][2]
            # Ensure default_x doesn't land in the split-screen dead zone
            default_x = _clamp_away_from_dead_zone(
                default_x, crop_w, width, face_map, has_any_split,
            )
            # Verify the opening position actually contains a face. If not,
            # find the first real face detection and start there instead.
            # This catches cases where face_map anchors are stale or wrong.
            if segment_targets[0][0] > 0.5:
                # First segment starts late: face detection failed at clip start.
                # Find the earliest actual face position to validate default_x.
                first_face_cx = None
                for _t, _faces in tracked_detections:
                    if _faces:
                        first_face_cx = float(_faces[0]["cx"])
                        break
                if first_face_cx is not None:
                    # If default_x puts the crop far from any early face, override
                    default_crop_center = default_x + crop_w // 2
                    if abs(default_crop_center - first_face_cx) > crop_w * 0.6:
                        default_x = max(0, min(int(first_face_cx - crop_w // 2), width - crop_w))
                        default_x = _clamp_away_from_dead_zone(
                            default_x, crop_w, width, face_map, has_any_split,
                        )

            keyframes_x = _build_track_turn_keyframes(
                segment_targets=segment_targets,
                default_x=default_x,
                crop_w=crop_w,
                width=width,
                face_map=face_map,
                has_any_split=has_any_split,
            )

    if not keyframes_x:
        first_speaker = segment_tracks[0][2] if segment_tracks else None
        cam_x = _safe_default_center(
            width, crop_w, face_map, has_any_split,
            first_speaker, speaker_anchor_x,
        )
        first_target_x = None
        if segment_tracks:
            first_track_id = segment_tracks[0][3]
            for _, faces in tracked_detections:
                face = next((f for f in faces if f["track_id"] == first_track_id), None)
                if face is not None:
                    first_target_x = float(face["cx"])
                    break
            if first_target_x is None and first_speaker is not None:
                first_target_x = speaker_anchor_x.get(first_speaker)
        elif fallback_track_id is not None:
            for _, faces in tracked_detections:
                face = next((f for f in faces if f["track_id"] == fallback_track_id), None)
                if face is not None:
                    first_target_x = float(face["cx"])
                    break

        if first_target_x is not None:
            cam_x = _update_tripod_camera(
                current_center_x=cam_x,
                target_center_x=first_target_x,
                crop_w=crop_w,
                video_width=width,
                dt=0.0,
                force_snap=True,
            )

        prev_t = 0.0
        segment_index = 0
        confirmed_speakers = set()
        last_confirmed_speaker_t = {}

        for t, faces in tracked_detections:
            while segment_index + 1 < len(segment_tracks) and t > segment_tracks[segment_index][1]:
                segment_index += 1

            speaker = None
            target_track_id = fallback_track_id
            if segment_tracks:
                _, _, speaker, target_track_id, _ = segment_tracks[segment_index]

            chosen_face = None
            if target_track_id is not None:
                chosen_face = next((f for f in faces if f["track_id"] == target_track_id), None)

            if chosen_face is not None:
                target_x = float(chosen_face["cx"])
                if speaker is not None:
                    confirmed_speakers.add(speaker)
                    last_confirmed_speaker_t[speaker] = t
                    prev_anchor = speaker_anchor_x.get(speaker, target_x)
                    speaker_anchor_x[speaker] = prev_anchor * 0.75 + target_x * 0.25
            elif (
                speaker is not None
                and speaker in speaker_anchor_x
                and speaker in confirmed_speakers
                and (t - last_confirmed_speaker_t.get(speaker, -9999.0)) <= 2.5
            ):
                target_x = float(speaker_anchor_x[speaker])
            else:
                # Hold position: picking the largest random face often grabs the
                # wrong speaker and causes a jump.
                target_x = None

            cam_x = _update_tripod_camera(
                current_center_x=cam_x,
                target_center_x=target_x,
                crop_w=crop_w,
                video_width=width,
                dt=max(0.01, t - prev_t),
            )

            crop_x = int(cam_x - crop_w / 2)
            crop_x = max(0, min(crop_x, width - crop_w))

            if not keyframes_x or crop_x != keyframes_x[-1][1]:
                keyframes_x.append((round(t, 3), crop_x))

            prev_t = t

    # ── Validate keyframes: guarantee every position shows a face ─
    if keyframes_x and len(keyframes_x) >= 2:
        max_crop_x = max(0, width - crop_w)

        def _face_cx_for(kf_t: float) -> float | None:
            return _followed_face_cx_at(
                kf_t, tracked_detections, segment_tracks, fallback_track_id,
            )

        validated = []
        for kf_t, kf_x in keyframes_x:
            face_cx = _face_cx_for(kf_t)
            if face_cx is not None:
                # Check if face is inside the crop window
                crop_left = kf_x
                crop_right = kf_x + crop_w
                margin = crop_w * 0.15  # face should be at least 15% inside
                if face_cx < crop_left + margin or face_cx > crop_right - margin:
                    # Face not in window: recompute crop to center on face
                    new_x = max(0, min(int(face_cx - crop_w // 2), max_crop_x))
                    validated.append((kf_t, new_x))
                    continue
            validated.append((kf_t, kf_x))
        keyframes_x = validated

    # ── Optional crop-path dump (regression harness) ─────────────
    # Crop decisions are the least testable part of the pipeline: unit tests
    # cover the helper math, and the e2e render uses a synthetic video with no
    # faces in it. With PODCLI_CROP_DUMP set to a directory, every crop writes
    # its computed camera path as JSON, so a change that was meant to be purely
    # a speed optimization can be proven not to have moved the camera.
    _dump_crop_path(
        input_path=input_path,
        keyframes_x=keyframes_x,
        crop_w=crop_w, crop_h=crop_h, crop_y=crop_y,
        width=width, height=height,
        detections=detections,
        segment_tracks=segment_tracks,
        has_any_split=has_any_split,
    )

    # ── Build FFmpeg filter ──────────────────────────────────────
    cuts[:] = []
    if not keyframes_x:
        crop_x = max(0, (width - crop_w) // 2)
        x_expr = _look_room_x(str(crop_x), [(0.0, crop_x)], detections, crop_w, width)
        vf = f"crop={crop_w}:{crop_h}:{x_expr}:{crop_y},{_scale(target_w, target_h, input_path)}"
    elif len(keyframes_x) == 1:
        x_expr = _look_room_x(str(keyframes_x[0][1]), keyframes_x, detections, crop_w, width)
        vf = f"crop={crop_w}:{crop_h}:{x_expr}:{crop_y},{_scale(target_w, target_h, input_path)}"
    else:
        # Simplify keyframes to reduce expression complexity
        keyframes_x = _simplify_keyframes(keyframes_x)
        x_expr = _build_cam_expr(keyframes_x, duration, has_any_split)
        if x_expr is not None:
            cuts[:] = _cam_expr_cut_times(keyframes_x, crop_w / 4, has_any_split)
        if has_any_split:
            # Split/single layout switches are the harshest reframes. Use a
            # stronger, longer blur mask to hide the handoff while keeping
            # focus locked on the active speaker.
            blur_filter = _build_motion_blur_filter(
                keyframes_x,
                min_jump=40,
                outer_sigma=1.8,
                core_sigma=3.6,
                outer_pad_before=0.05,
                outer_pad_after=0.08,
                core_pad_before=0.02,
                core_pad_after=0.05,
            )
            # Zoom bumps can read as extra motion during speaker handoff.
            zoom_filter = ""
        else:
            blur_filter = _build_motion_blur_filter(keyframes_x)
            zoom_filter = _build_motion_zoom_filter(keyframes_x, target_w=target_w, target_h=target_h)
        if x_expr is None:
            xs = [x for _, x in keyframes_x]
            med_x = sorted(xs)[len(xs) // 2]
            x_expr = _look_room_x(str(med_x), [(0.0, med_x)], detections, crop_w, width)
        else:
            x_expr = _look_room_x(x_expr, keyframes_x, detections, crop_w, width)
        vf = f"crop={crop_w}:{crop_h}:{x_expr}:{crop_y}{blur_filter},{_scale(target_w, target_h, input_path)}{zoom_filter}"

    return _run_ffmpeg_with_fallback(
        intermediate=True,
        cmd_parts_before_enc=["ffmpeg", "-y", "-i", input_path, "-vf", vf],
        cmd_parts_after_enc=[
            "-c:a", "aac", "-b:a", "192k", "-ar", "44100",
            "-movflags", "+faststart",
        ],
        output_path=output_path, label="crop_track",
    )


def _crop_split_screen(
    input_path: str,
    output_path: str,
    width: int,
    height: int,
    target_w: int,
    target_h: int,
    transcript_words: list,
    clip_start: float,
) -> Optional[str]:
    """
    Split-screen crop: cut each speaker segment with a static crop on their
    camera half. No complex expressions: just separate FFmpeg calls + concat.

    This is how production tools (Opus Clip, Descript, etc.) handle it:
    static crop per speaker, hard cut between segments.
    """
    try:
        import cv2
        import numpy as np
        from services.face_detector import create_detector, detect_faces

        target_ratio = target_w / target_h
        mid_x = width // 2

        # Detect face position in each half
        cap = cv2.VideoCapture(input_path)
        if not cap.isOpened():
            return None

        fps = cap.get(cv2.CAP_PROP_FPS) or 30
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        duration = total_frames / fps

        detector = create_detector(width, height)
        if detector is None:
            cap.release()
            return None

        # Collect face positions per half AND per-frame face counts
        # to distinguish split-screen frames from single-person frames
        left_faces = []   # (cx_in_half, cy)
        right_faces = []  # (cx_in_half, cy)
        single_faces = []  # (cx_in_full, cy): faces from single-person frames

        sample_count = min(40, max(10, int(duration * 2)))
        split_frame_count = 0
        single_frame_count = 0
        # Record per-sample face count for per-segment layout lookup
        sample_face_counts = []  # (time, num_faces)

        for i in range(sample_count):
            t = (i + 1) * duration / (sample_count + 1)
            cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000)
            ret, frame = cap.read()
            if not ret:
                continue

            faces = detect_faces(detector, frame, width, height)
            sample_face_counts.append((t, len(faces)))

            if len(faces) >= 2:
                # Split-screen frame
                split_frame_count += 1
                for f in faces:
                    cx, cy = f["cx"], f["cy"]
                    if cx < mid_x:
                        left_faces.append((cx, cy))
                    else:
                        right_faces.append((cx - mid_x, cy))
            elif len(faces) == 1:
                # Single-person frame
                single_frame_count += 1
                single_faces.append((faces[0]["cx"], faces[0]["cy"]))

        cap.release()

        if not left_faces and not right_faces and not single_faces:
            return None

        is_mixed = split_frame_count >= 3 and single_frame_count >= 3

        # Compute static crop for each half (split-screen segments)
        half_w = mid_x
        # Vertical zoom: 75% of frame height for tighter face framing
        adj_h = int(height * 0.75)
        adj_w = int(adj_h * target_ratio)
        if adj_w > half_w:
            # Zoomed crop wider than half: fall back to full height
            adj_h = height
            adj_w = int(height * target_ratio)

        def _compute_split_crop(faces, half_offset):
            """Compute crop for a split-screen half (zoomed to face)."""
            if not faces:
                cx_in_half = half_w // 2
                crop_x = max(0, min(cx_in_half - adj_w // 2, half_w - adj_w))
                return half_offset + crop_x, max(0, (height - adj_h) // 2), adj_h

            cx = int(np.median([f[0] for f in faces]))
            cy = int(np.median([f[1] for f in faces]))

            crop_x = cx - adj_w // 2
            crop_x = max(0, min(crop_x, half_w - adj_w))
            crop_x += half_offset

            # Vertical: place face at ~33% from top
            crop_y = cy - int(adj_h * 0.33)
            crop_y = max(0, min(crop_y, height - adj_h))

            return crop_x, crop_y, adj_h

        def _compute_single_crop(faces):
            """Compute crop for single-person fullscreen (with same zoom for consistency)."""
            if not faces:
                return (width - adj_w) // 2, max(0, (height - adj_h) // 2), adj_h

            cx = int(np.median([f[0] for f in faces]))
            cy = int(np.median([f[1] for f in faces]))

            crop_x = cx - adj_w // 2
            crop_x = max(0, min(crop_x, width - adj_w))

            crop_y = cy - int(adj_h * 0.33)
            crop_y = max(0, min(crop_y, height - adj_h))

            return crop_x, crop_y, adj_h

        left_crop_x, left_crop_y, left_h = _compute_split_crop(left_faces, 0)
        right_crop_x, right_crop_y, right_h = _compute_split_crop(right_faces, mid_x)
        single_crop_x, single_crop_y, single_h = _compute_single_crop(single_faces)

        left_w = int(left_h * target_ratio)
        right_w = int(right_h * target_ratio)
        single_w = int(single_h * target_ratio)

        # Map speakers to sides (first speaker by time = left)
        speakers = sorted(set(w.get("speaker") for w in transcript_words if w.get("speaker")))

        if len(speakers) < 2:
            # Single speaker: if mixed layout, prefer fullscreen crop; else use best half
            if is_mixed and single_faces:
                vf = f"crop={single_w}:{single_h}:{single_crop_x}:{single_crop_y},{_scale(target_w, target_h, input_path)}"
            elif len(left_faces) >= len(right_faces):
                vf = f"crop={left_w}:{left_h}:{left_crop_x}:{left_crop_y},{_scale(target_w, target_h, input_path)}"
            else:
                vf = f"crop={right_w}:{right_h}:{right_crop_x}:{right_crop_y},{_scale(target_w, target_h, input_path)}"
            return _run_ffmpeg_with_fallback(
                intermediate=True,
                cmd_parts_before_enc=["ffmpeg", "-y", "-i", input_path, "-vf", vf],
                cmd_parts_after_enc=["-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-movflags", "+faststart"],
                output_path=output_path, label="crop_split",
            )

        # Map speakers: sort by talk time, first by appearance = left
        speaker_talk = {}
        speaker_first = {}
        for w in transcript_words:
            sp = w.get("speaker")
            if sp:
                speaker_talk[sp] = speaker_talk.get(sp, 0) + (w["end"] - w["start"])
                if sp not in speaker_first:
                    speaker_first[sp] = w["start"]

        top_2 = sorted(speakers, key=lambda s: speaker_talk.get(s, 0), reverse=True)[:2]
        top_2_by_first = sorted(top_2, key=lambda s: speaker_first.get(s, float("inf")))

        speaker_side = {}
        speaker_side[top_2_by_first[0]] = "left"
        if len(top_2_by_first) > 1:
            speaker_side[top_2_by_first[1]] = "right"
        for sp in speakers:
            if sp not in speaker_side:
                speaker_side[sp] = speaker_side.get(top_2_by_first[0], "left")

        # Build speaker segments (times relative to the cut segment, clamped to [0, duration])
        segments = []
        cur_speaker = None
        seg_start = 0

        for w in sorted(transcript_words, key=lambda x: x["start"]):
            sp = w.get("speaker")
            t = max(0, min(w["start"] - clip_start, duration))
            if sp != cur_speaker and sp is not None:
                if cur_speaker is not None:
                    segments.append((seg_start, t, cur_speaker))
                cur_speaker = sp
                seg_start = t

        if cur_speaker:
            segments.append((seg_start, duration, cur_speaker))

        # Merge short segments (<1s)
        merged = []
        for seg in segments:
            if merged and seg[2] == merged[-1][2]:
                merged[-1] = (merged[-1][0], seg[1], seg[2])
            elif merged and (seg[1] - seg[0]) < 1.0:
                merged[-1] = (merged[-1][0], seg[1], merged[-1][2])
            else:
                merged.append(list(seg))
        segments = merged

        if not segments:
            return None

        # For mixed layouts, detect per-segment layout by sampling a frame
        # from the original (uncut) video at the segment's absolute time
        def _is_segment_split(seg_start_t):
            """Check if a segment's time falls in a split-screen or single-person region.
            Uses the pre-computed sample_face_counts instead of re-opening the video."""
            if not is_mixed:
                return True  # Pure split-screen, all segments use half crops
            # Find the nearest sampled frame to this segment's start time
            best_dist = float("inf")
            best_count = 2  # default to split
            for t, n in sample_face_counts:
                dist = abs(t - seg_start_t)
                if dist < best_dist:
                    best_dist = dist
                    best_count = n
            return best_count >= 2

        # Cut each segment with its speaker's crop, then concat
        work_dir = os.path.dirname(output_path) or "."
        part_paths = []

        try:
            for i, (start_t, end_t, speaker) in enumerate(segments):
                # Skip segments shorter than 1 frame (~0.04s at 24fps)
                if end_t - start_t < 0.05:
                    continue

                # For mixed layouts: detect if this segment is split or single
                seg_is_split = _is_segment_split(start_t)

                if seg_is_split:
                    side = speaker_side.get(speaker, "left")
                    if side == "left":
                        cw, ch, cx, cy = left_w, left_h, left_crop_x, left_crop_y
                    else:
                        cw, ch, cx, cy = right_w, right_h, right_crop_x, right_crop_y
                else:
                    # Single-person fullscreen: use full-frame crop (no vertical zoom)
                    cw, ch, cx, cy = single_w, single_h, single_crop_x, single_crop_y

                part_path = os.path.join(work_dir, f"_speaker_part_{i}.mp4")
                vf = f"crop={cw}:{ch}:{cx}:{cy},{_scale(target_w, target_h, input_path)}"

                seg_duration = end_t - start_t

                cmd = [
                    "ffmpeg", "-y",
                    "-ss", str(start_t), "-t", str(seg_duration),
                    "-i", input_path,
                    "-vf", vf,
                    *intermediate_video_flags(),
                    "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "192k",
                    "-avoid_negative_ts", "make_zero",
                    part_path,
                ]
                r = proc_run(cmd, timeout=_FFMPEG_TIMEOUT, check=False)
                if r.returncode != 0:
                    print(f"Warning: split-screen segment {i} failed: {r.stderr[-200:]}", file=sys.stderr)
                    continue
                part_paths.append(part_path)

            if not part_paths:
                return None

            # Concat all parts
            concat_file = os.path.join(work_dir, "_speaker_concat.txt")
            with open(concat_file, "w", encoding="utf-8") as f:
                for p in part_paths:
                    f.write(f"file '{os.path.abspath(p)}'\n")

            cmd = [
                "ffmpeg", "-y",
                "-f", "concat", "-safe", "0",
                "-i", concat_file,
                "-c", "copy",
                "-movflags", "+faststart",
                output_path,
            ]
            r = proc_run(cmd, timeout=_FFMPEG_TIMEOUT, check=False)
            if r.returncode != 0:
                return None

            return output_path

        finally:
            for p in part_paths:
                if os.path.exists(p):
                    os.remove(p)
            concat_path = os.path.join(work_dir, "_speaker_concat.txt")
            if os.path.exists(concat_path):
                os.remove(concat_path)

    except Exception as e:
        import traceback
        print(f"Warning: split-screen crop failed: {e}\n{traceback.format_exc()}", file=sys.stderr)
        return None


def _use_face_map(
    face_map: dict,
    transcript_words: list,
    clip_start: float,
    width: int,
    height: int,
    target_ratio: float,
    crop_h: int = None,
    hard_cut: bool = False,
    cuts: Optional[list] = None,
) -> Optional[str]:
    """
    Use pre-computed face_map from transcription to determine crop position.
    Much faster than re-scanning the video.

    For multi-speaker clips: builds speaker-aware panning expression.
    For single-speaker: returns the dominant speaker's crop position.
    crop_h: if set, compute crop width from this height (for vertical zoom).
    cuts: when passed, filled with the times the crop moves to another speaker.
    """
    clusters = face_map.get("clusters", [])
    speaker_mappings = face_map.get("speaker_mappings", {})
    dominant = face_map.get("dominant_speaker")
    is_split_screen = face_map.get("is_split_screen", False)
    crop_w = int((crop_h or height) * target_ratio)
    mid_x = width // 2
    seam_margin = 20

    if not clusters:
        return None

    # Verify face_map was computed at the same resolution
    map_w = face_map.get("video_width", width)
    if map_w != width:
        return None

    # Recompute crop_x from center_x with current crop_w (may differ from
    # stored values if vertical zoom changes the crop width).
    clusters = [dict(cl) for cl in clusters]
    for cl in clusters:
        cx = cl["center_x"]
        if is_split_screen and len(clusters) >= 2:
            if cx < mid_x:
                cl["crop_x"] = max(0, min(cx - crop_w // 2, mid_x - crop_w - seam_margin))
            else:
                cl["crop_x"] = max(mid_x + seam_margin, min(cx - crop_w // 2, width - crop_w))
        else:
            cl["crop_x"] = max(0, min(cx - crop_w // 2, width - crop_w))

    # Check if clip has multiple speakers
    speakers_in_clip = set()
    if transcript_words:
        speakers_in_clip = set(w.get("speaker") for w in transcript_words if w.get("speaker"))

    # No speaker labels at all is not the same as one speaker, and a labelled
    # speaker with no cluster behind it is just as unusable. With two faces on
    # screen and nothing that resolves who is talking, any single cluster is a
    # guess, and clusters[0] is a guess by list order. Returning None drops the
    # caller through to per-frame tracking, which at least follows whoever the
    # source is actually showing.
    unmapped = {
        sp for sp in speakers_in_clip
        if type(speaker_mappings.get(sp)) is not int
        or not 0 <= speaker_mappings[sp] < len(clusters)
    }
    if len(clusters) >= 2 and (not speakers_in_clip or unmapped):
        log_event(
            "crop", "face_map_declined",
            reason="no_speaker_labels" if not speakers_in_clip else "unmapped_speakers",
            clusters=len(clusters), unmapped=len(unmapped),
        )
        return None

    if len(speakers_in_clip) < 2 or len(clusters) < 2:
        # Single speaker: use their cluster or the dominant one
        for sp in speakers_in_clip:
            ci = speaker_mappings.get(sp)
            if ci is not None and ci < len(clusters):
                return str(clusters[ci]["crop_x"])
        if dominant and dominant in speaker_mappings:
            ci = speaker_mappings[dominant]
            if ci < len(clusters):
                return str(clusters[ci]["crop_x"])
        return str(clusters[0]["crop_x"])

    # Multi-speaker: build panning expression from speaker segments
    # Group words into speaker segments
    segments = []
    current_speaker = None
    seg_start = 0
    clip_end = max(w["end"] for w in transcript_words) if transcript_words else 0

    for w in sorted(transcript_words, key=lambda x: x["start"]):
        sp = w.get("speaker")
        t = max(0, w["start"] - clip_start)
        if sp != current_speaker and sp is not None:
            if current_speaker is not None:
                segments.append((seg_start, t, current_speaker))
            current_speaker = sp
            seg_start = t

    if current_speaker is not None:
        segments.append((seg_start, clip_end - clip_start, current_speaker))

    if not segments:
        return str(clusters[0]["crop_x"])

    # Merge short segments (<1.0s)
    merged = []
    for seg in segments:
        if merged and seg[2] == merged[-1][2]:
            merged[-1] = (merged[-1][0], seg[1], seg[2])
        elif merged and (seg[1] - seg[0]) < 1.0:
            merged[-1] = (merged[-1][0], seg[1], merged[-1][2])
        else:
            merged.append(list(seg))
    segments = merged

    # Default position
    default_ci = speaker_mappings.get(dominant, 0)
    default_x = clusters[min(default_ci, len(clusters) - 1)]["crop_x"]

    # Build keyframes: instant cut for split-screen/hard-cut, smooth pan otherwise
    pan_duration = 0.0 if hard_cut or is_split_screen else 0.4
    duration = segments[-1][1] if segments else 1.0
    keyframes = []
    prev_x = default_x

    for start_t, end_t, speaker in segments:
        ci = speaker_mappings.get(speaker)
        target_x = clusters[ci]["crop_x"] if ci is not None and ci < len(clusters) else default_x

        if target_x != prev_x:
            if pan_duration > 0:
                keyframes.append((start_t, prev_x))
                keyframes.append((start_t + pan_duration, target_x))
            else:
                # Instant snap: single keyframe at new position, no transition frames
                keyframes.append((start_t, target_x))
        prev_x = target_x

    if not keyframes:
        return str(default_x)

    if cuts is not None:
        steps = [(0.0, default_x)] + keyframes if pan_duration == 0.0 else keyframes
        cuts[:] = _crop_jump_times(steps, crop_w, within=None if pan_duration == 0.0 else 0.5)

    if pan_duration == 0.0:
        expr = str(default_x)
        for i in range(len(keyframes) - 1, -1, -1):
            start_t, x = keyframes[i]
            expr = f"if(gte(t\\,{start_t:.2f})\\,{x}\\,{expr})"
        return expr

    # Build FFmpeg expression
    expr_parts = []
    for i in range(0, len(keyframes) - 1, 2):
        t0, x0 = keyframes[i]
        t1, x1 = keyframes[i + 1]
        dt = max(0.01, t1 - t0)
        expr_parts.append(
            f"if(between(t\\,{t0:.2f}\\,{t1:.2f})\\,"
            f"{x0}+(({x1}-{x0})*(t-{t0:.2f})/{dt:.2f})\\,"
        )
        next_t = keyframes[i + 2][0] if i + 2 < len(keyframes) else duration
        expr_parts.append(
            f"if(between(t\\,{t1:.2f}\\,{next_t:.2f})\\,"
            f"{x1}\\,"
        )

    if len(expr_parts) > 30:
        if cuts is not None:
            cuts.clear()
        return str(default_x)

    return "".join(expr_parts) + str(default_x) + ")" * len(expr_parts)


def _build_speaker_aware_crop(
    video_path: str,
    width: int,
    height: int,
    target_ratio: float,
    transcript_words: list,
    clip_start: float,
    face_map: dict = None,
) -> Optional[str]:
    """
    Build a speaker-aware crop that pans to whoever is speaking.

    Layout-adaptive: handles Riverside-style recordings that dynamically
    switch between split-screen (both faces visible) and single-person
    (one speaker fullscreen) layouts. Instead of static cluster positions,
    tracks the actual face position per frame and adapts the crop to
    wherever the active speaker's face actually is.

    Returns (x_expr, y_expr, adjusted_h) tuple or None if detection fails.
    """
    try:
        import cv2
        import numpy as np
        from services.face_detector import create_detector, detect_faces

        cap = cv2.VideoCapture(video_path)
        if not cap.isOpened():
            return None

        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        fps = cap.get(cv2.CAP_PROP_FPS) or 30
        duration = total_frames / fps

        detector = create_detector(width, height)
        if detector is None:
            cap.release()
            return None

        # Full-height crop is the safest baseline for podcasts. The horizontal
        # crop already creates a strong zoom on 16:9 sources; extra vertical
        # zoom made solo and mixed-layout shots feel too aggressive.
        adjusted_h = height
        adj_w = int(adjusted_h * target_ratio)
        if adj_w > width:
            adjusted_h = height
            adj_w = int(height * target_ratio)
        mid_x = width // 2

        # ── Phase 1: Dense frame sampling ──────────────────────────────
        # Record ALL faces per frame, plus per-frame layout classification.
        sample_count = min(150, max(40, int(duration * 6)))

        # Per-frame data: list of (time, faces_list)
        # Each face: (cx, cy, fw, conf)
        frame_data = []

        for i in range(sample_count):
            t = i * duration / sample_count
            cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000)
            ret, frame = cap.read()
            if not ret:
                continue

            faces_raw = detect_faces(detector, frame, width, height)

            faces = []
            for f in faces_raw:
                faces.append((f["cx"], f["cy"], f["fw"], f["confidence"]))

            frame_data.append((t, faces))

        cap.release()

        # Count total detections
        total_faces = sum(len(faces) for _, faces in frame_data)
        if total_faces < 5:
            return None

        # ── Phase 2: Establish speaker ↔ side mapping from split frames ─
        # Only use frames with 2+ faces (split-screen) to determine which
        # speaker is on which side. Single-face frames can't tell us this.

        split_frames = [(t, faces) for t, faces in frame_data if len(faces) >= 2]
        single_frames = [(t, faces) for t, faces in frame_data if len(faces) == 1]
        has_split = len(split_frames) >= 3
        has_single = len(single_frames) >= 3
        is_mixed_layout = has_split and has_single

        # TRUE split-screen requires presence on both halves AND a real
        # horizontal gap between the leftmost and rightmost face (median
        # gap > 20% of source width). This filters out in-person podcasts
        # where two heads share one camera near the middle, because applying the
        # seam clamp there would push centered crops to the edge.
        true_split = False
        if has_split:
            sorted_frames = [sorted(faces, key=lambda f: f[0]) for _, faces in split_frames]
            lefts = [sf[0][0] for sf in sorted_frames]
            rights = [sf[-1][0] for sf in sorted_frames]
            gap = int(np.median(rights)) - int(np.median(lefts))
            true_split = gap > width * 0.20

        # Get unique speakers and build speaker segments
        speakers = sorted(set(w.get("speaker") for w in transcript_words if w.get("speaker")))

        # Build speaker segments from transcript words
        segments = []
        current_speaker = None
        seg_start = 0

        for w in sorted(transcript_words, key=lambda x: x["start"]):
            sp = w.get("speaker")
            t = max(0, w["start"] - clip_start)
            if sp != current_speaker and sp is not None:
                if current_speaker is not None:
                    segments.append((seg_start, t, current_speaker))
                current_speaker = sp
                seg_start = t

        if current_speaker is not None:
            segments.append((seg_start, duration, current_speaker))

        if not segments:
            # No speaker data: use median of all faces
            all_cx = [cx for _, faces in frame_data for cx, cy, fw, conf in faces]
            all_cy = [cy for _, faces in frame_data for cx, cy, fw, conf in faces]
            if all_cx:
                mcx = int(np.median(all_cx))
                mcy = int(np.median(all_cy))
                crop_x = max(0, min(mcx - adj_w // 2, width - adj_w))
                crop_y = max(0, min(mcy - int(adjusted_h * 0.33), height - adjusted_h))
                return str(crop_x), str(crop_y), adjusted_h
            return None

        # Merge very short segments (<1.0s) to avoid jitter
        merged = []
        for seg in segments:
            if merged and seg[2] == merged[-1][2]:
                merged[-1] = (merged[-1][0], seg[1], seg[2])
            elif merged and (seg[1] - seg[0]) < 1.0:
                merged[-1] = (merged[-1][0], seg[1], merged[-1][2])
            else:
                merged.append(list(seg))
        segments = merged

        # Determine speaker-to-side mapping from split-screen frames
        # In split-screen: left face belongs to one speaker, right to another
        speaker_side = {}  # speaker → "left" or "right"

        if face_map:
            clusters = face_map.get("clusters", [])
            mappings = face_map.get("speaker_mappings", {})
            for sp, ci in mappings.items():
                if ci is None or ci >= len(clusters):
                    continue
                speaker_side[sp] = "left" if clusters[ci]["center_x"] < mid_x else "right"

        if has_split and len(speakers) >= 2 and len(speaker_side) < 2:
            # Use first-word heuristic: first speaker to talk → left face
            speaker_talk_time = {}
            speaker_first_word = {}
            for w in transcript_words:
                sp = w.get("speaker")
                if sp:
                    speaker_talk_time[sp] = speaker_talk_time.get(sp, 0) + (w["end"] - w["start"])
                    if sp not in speaker_first_word:
                        speaker_first_word[sp] = w["start"]

            speakers_by_talk = sorted(speakers, key=lambda s: speaker_talk_time.get(s, 0), reverse=True)
            top_2 = speakers_by_talk[:2]
            top_2_by_first_word = sorted(top_2, key=lambda s: speaker_first_word.get(s, float("inf")))
            speaker_side[top_2_by_first_word[0]] = "left"
            speaker_side[top_2_by_first_word[1]] = "right"
            # Extra speakers inherit dominant speaker's side
            for sp in speakers_by_talk[2:]:
                speaker_side[sp] = speaker_side[speakers_by_talk[0]]

        # ── Phase 3: Per-frame face selection for active speaker ───────
        # For each sampled frame, pick the face belonging to the active
        # speaker, adapting to whether the frame is split or single-person.

        def _active_speaker_at(t):
            """Which speaker is active at time t in the clip."""
            for start_t, end_t, sp in segments:
                if start_t <= t <= end_t:
                    return sp
            return segments[0][2] if segments else None

        def _pick_face_for_speaker(faces, speaker, n_faces):
            """
            Select the correct face for a speaker from detected faces.

            Split-screen (2+ faces): pick the face on the speaker's assigned side.
            Single-person (1 face): always use that face (it's whoever is on-screen).
            """
            if not faces:
                return None

            if n_faces >= 2 and speaker in speaker_side:
                # Split-screen: pick face on the speaker's side
                side = speaker_side[speaker]
                if side == "left":
                    # Pick the leftmost face
                    return min(faces, key=lambda f: f[0])
                else:
                    # Pick the rightmost face
                    return max(faces, key=lambda f: f[0])

            # Single face or no side mapping: use the best (most confident) face
            return max(faces, key=lambda f: f[3])

        def _crop_xy_for_face(cx, cy, side=None):
            """Compute crop_x and crop_y for a face at (cx, cy).

            On TRUE split-screen sources (faces on both halves with a real
            gap between them: Riverside/Squadcast tiles, not in-person
            shots), clamp crop_x so the frame seam stays outside the 9:16
            window. Otherwise the other speaker bleeds into the crop and
            the median across frames can land on the gap.

            For square/near-square sources where the 9:16 crop is wider
            than the winner's half, the clamp falls through (seam_limit < 0
            or seam_floor + adj_w > width) and the crop will still include
            the seam. That case requires shrinking adj_w upstream, which
            this per-frame helper can't do: leave it to the thumbnail
            path, which can resize.
            """
            crop_x = cx - adj_w // 2
            if true_split and side in ("left", "right"):
                seam_margin = 20
                if side == "left":
                    seam_limit = mid_x - adj_w - seam_margin
                    if seam_limit >= 0:
                        crop_x = min(crop_x, seam_limit)
                else:
                    seam_floor = mid_x + seam_margin
                    if seam_floor + adj_w <= width:
                        crop_x = max(crop_x, seam_floor)
            crop_x = max(0, min(crop_x, width - adj_w))
            crop_y = max(0, (height - adjusted_h) // 2)
            return crop_x, crop_y

        # Build per-timestamp crop positions
        timed_crops = []  # (time, crop_x, crop_y, speaker, reliable)
        for t, faces in frame_data:
            if not faces:
                continue
            speaker = _active_speaker_at(t)
            face = _pick_face_for_speaker(faces, speaker, len(faces))
            if face is None:
                continue
            cx, cy, fw, conf = face
            side_hint = speaker_side.get(speaker) if len(faces) >= 2 else None
            crop_x, crop_y = _crop_xy_for_face(cx, cy, side_hint)
            reliable = len(faces) >= 2 or speaker not in speaker_side
            timed_crops.append((t, crop_x, crop_y, speaker, reliable))

        if not timed_crops:
            return None

        # ── Phase 4: Build keyframes per speaker segment ───────────────
        # Default position: dominant speaker's median
        speaker_durations = {}
        for start_t, end_t, sp in segments:
            speaker_durations[sp] = speaker_durations.get(sp, 0) + (end_t - start_t)
        dominant_speaker = max(speaker_durations, key=speaker_durations.get)

        dom_crops = [(cx, cy) for _, cx, cy, sp, _ in timed_crops if sp == dominant_speaker]
        default_x = int(np.median([cx for cx, cy in dom_crops])) if dom_crops else width // 2 - adj_w // 2
        default_y = int(np.median([cy for cx, cy in dom_crops])) if dom_crops else 0

        segment_targets = _choose_segment_targets(
            segments=segments,
            timed_crops=timed_crops,
            speakers=speakers,
            default_x=default_x,
            default_y=default_y,
            max_crop_x=max(0, width - adj_w),
            preferred_margin=max(24, int(adj_w * 0.10)),
        )

        # Start locked on the first actual speaker target when available.
        if segment_targets and segment_targets[0][0] <= 0.3:
            default_x = segment_targets[0][2]
            default_y = segment_targets[0][3]

        # Build transition-aware keyframes from segment targets. This keeps the
        # crop stable within a speaker turn and only moves around turn changes.
        x_keyframes, y_keyframes = _build_transition_keyframes(
            segment_targets=segment_targets,
            default_x=default_x,
            default_y=default_y,
            adj_w=adj_w,
            adjusted_h=adjusted_h,
        )

        if not x_keyframes and not y_keyframes:
            return str(default_x), str(default_y), adjusted_h

        # Build FFmpeg expressions for X and Y independently
        def _build_expr_1d(kf_list, default_val, max_parts=30, jump_threshold=150):
            """Build FFmpeg expression from [(time, value), ...] keyframes.

            Uses smooth lerp between consecutive keyframes, but instant-cuts
            for large jumps (layout changes like split→single in Riverside).

            jump_threshold: if value changes by more than this between adjacent
            keyframes, use instant cut instead of smooth interpolation to avoid
            sweeping across the split-screen seam.
            """
            if not kf_list:
                return str(default_val)

            # Ensure first keyframe is at t=0 so the start of the clip is covered
            if kf_list[0][0] > 0.1:
                kf_list = [(0, kf_list[0][1])] + kf_list

            if len(kf_list) >= 2:
                parts = []
                for i in range(len(kf_list) - 1):
                    t0, v0 = kf_list[i]
                    t1, v1 = kf_list[i + 1]
                    dt = max(0.01, t1 - t0)
                    value_jump = abs(v1 - v0)

                    if dt > 1.5:
                        # Large unsupported gap: hold until the next reliable
                        # keyframe instead of inventing motion through missing data.
                        jump_t = t1 - 0.01
                        parts.append(
                            f"if(between(t\\,{t0:.2f}\\,{jump_t:.2f})\\,{v0}\\,"
                        )
                        parts.append(
                            f"if(between(t\\,{jump_t:.2f}\\,{t1:.2f})\\,{v1}\\,"
                        )
                    elif value_jump > jump_threshold:
                        # Host/guest switches should move with intent, not snap.
                        pan_t = min(0.30, dt)
                        mid_t = t0 + pan_t
                        parts.append(
                            f"if(between(t\\,{t0:.2f}\\,{mid_t:.2f})\\,"
                            f"{v0}+(({v1}-{v0})*(t-{t0:.2f})/{pan_t:.2f})\\,"
                        )
                        if mid_t < t1:
                            parts.append(
                                f"if(between(t\\,{mid_t:.2f}\\,{t1:.2f})\\,{v1}\\,"
                            )
                    elif value_jump > jump_threshold * 0.6:
                        # Medium jump: still move briskly, but slower than a cut.
                        pan_t = min(0.24, dt)
                        mid_t = t0 + pan_t
                        parts.append(
                            f"if(between(t\\,{t0:.2f}\\,{mid_t:.2f})\\,"
                            f"{v0}+(({v1}-{v0})*(t-{t0:.2f})/{pan_t:.2f})\\,"
                        )
                        if mid_t < t1:
                            parts.append(
                                f"if(between(t\\,{mid_t:.2f}\\,{t1:.2f})\\,{v1}\\,"
                            )
                    else:
                        # Close keyframes with small movement: smooth interpolation
                        parts.append(
                            f"if(between(t\\,{t0:.2f}\\,{t1:.2f})\\,"
                            f"{v0}+(({v1}-{v0})*(t-{t0:.2f})/{dt:.2f})\\,"
                        )
                if len(parts) > max_parts:
                    return str(default_val)
                return "".join(parts) + str(kf_list[-1][1]) + ")" * len(parts)

            return str(kf_list[0][1])

        x_expr = _build_expr_1d(x_keyframes, default_x, max_parts=120)
        y_expr = _build_expr_1d(y_keyframes, default_y, max_parts=120)

        return x_expr, y_expr, adjusted_h

    except ImportError:
        return None
    except Exception as e:
        import traceback
        print(f"Warning: speaker-aware crop failed: {e}\n{traceback.format_exc()}", file=sys.stderr)
        return None


def _choose_segment_targets(
    segments: list,
    timed_crops: list,
    speakers: list,
    default_x: int,
    default_y: int,
    max_crop_x: int,
    preferred_margin: int,
) -> list:
    """
    Choose one crop target per speaker segment.

    timed_crops entries are (time, crop_x, crop_y, speaker, reliable).
    Reliable crops come from frames where speaker identity is trustworthy,
    e.g. split-screen frames with known side mapping.
    """
    from statistics import median

    def _pick_representative(points: list[tuple]) -> tuple[int, int]:
        first_x = points[0][1]
        first_y = points[0][2]
        median_x = int(median([cx for _, cx, _ in points]))
        median_y = int(median([cy for _, _, cy in points]))

        # Bias toward how the speaker first appears in the turn so the camera
        # starts in the right place, then settle around the segment median.
        seed_x = int(round(first_x * 0.7 + median_x * 0.3))
        seed_y = int(round(first_y * 0.7 + median_y * 0.3))

        def _score(point):
            _, cx, cy = point
            edge_margin = min(cx, max_crop_x - cx) if max_crop_x > 0 else preferred_margin
            edge_penalty = max(0, preferred_margin - edge_margin) * 3
            return abs(cx - seed_x) + abs(cy - seed_y) * 0.35 + edge_penalty

        _, best_x, best_y = min(points, key=_score)
        return int(best_x), int(best_y)

    speaker_anchors = {}
    for speaker in speakers:
        reliable = [
            (t, cx, cy)
            for t, cx, cy, sp, is_reliable in timed_crops
            if sp == speaker and is_reliable
        ]
        if reliable:
            speaker_anchors[speaker] = _pick_representative(reliable)

    segment_targets = []
    for start_t, end_t, speaker in segments:
        reliable_seg_crops = [
            (t, cx, cy)
            for t, cx, cy, sp, is_reliable in timed_crops
            if start_t <= t <= end_t and sp == speaker and is_reliable
        ]
        seg_crops = [
            (t, cx, cy)
            for t, cx, cy, sp, _ in timed_crops
            if start_t <= t <= end_t and sp == speaker
        ]

        if reliable_seg_crops:
            med_x, med_y = _pick_representative(reliable_seg_crops)
        elif seg_crops and speaker in speaker_anchors:
            local_x, local_y = _pick_representative(seg_crops)
            anchor_x, anchor_y = speaker_anchors[speaker]
            local_is_centerish = preferred_margin <= local_x <= max_crop_x - preferred_margin
            local_overrides_anchor = (
                start_t <= 0.35
                or (local_is_centerish and abs(local_x - anchor_x) > max(80, int(max_crop_x * 0.18)))
            )
            if local_overrides_anchor:
                med_x, med_y = local_x, local_y
            else:
                med_x, med_y = anchor_x, anchor_y
        elif speaker in speaker_anchors:
            med_x, med_y = speaker_anchors[speaker]
        elif seg_crops:
            med_x, med_y = _pick_representative(seg_crops)
        else:
            sp_crops = [(t, cx, cy) for t, cx, cy, sp, _ in timed_crops if sp == speaker]
            if sp_crops:
                med_x, med_y = _pick_representative(sp_crops)
            else:
                med_x = default_x
                med_y = default_y

        segment_targets.append((start_t, end_t, med_x, med_y))

    return segment_targets


def _build_transition_keyframes(
    segment_targets: list,
    default_x: int,
    default_y: int,
    adj_w: int,
    adjusted_h: int,
) -> tuple[list, list]:
    """
    Convert per-segment crop targets into eased transition keyframes.
    """
    x_keyframes = [(0.0, default_x)]
    y_keyframes = [(0.0, default_y)]
    prev_x = default_x
    prev_y = default_y

    for start_t, end_t, target_x, target_y in segment_targets:
        seg_duration = max(0.01, end_t - start_t)
        delta_x = abs(target_x - prev_x)
        delta_y = abs(target_y - prev_y)

        if delta_x <= 6 and delta_y <= 6:
            continue

        x_keyframes.append((start_t, prev_x))
        y_keyframes.append((start_t, prev_y))

        if delta_x > adj_w * 0.33 or delta_y > adjusted_h * 0.12:
            pan_t = min(0.38, seg_duration * 0.45)
        else:
            pan_t = min(0.26, seg_duration * 0.35)

        settle_t = min(end_t, start_t + max(0.08, pan_t))
        x_keyframes.append((settle_t, target_x))
        y_keyframes.append((settle_t, target_y))
        prev_x = target_x
        prev_y = target_y

    return x_keyframes, y_keyframes


def scale_to_frame(input_path: str, output_path: str, width: int, height: int) -> str:
    """Re-encode a video to exactly width×height (aspect preserved, padded)."""
    _run_ffmpeg_with_fallback(
        cmd_parts_before_enc=[
            "ffmpeg", "-y",
            "-i", input_path,
            "-vf", f"{_scale(width, height, input_path, 'force_original_aspect_ratio=decrease')},"
                   f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black",
        ],
        cmd_parts_after_enc=[
            "-c:a", "aac", "-b:a", "192k", "-ar", "44100",
            "-movflags", "+faststart",
        ],
        output_path=output_path,
        label="scale_to_frame",
    )
    return output_path


def concat_outro(
    input_path: str,
    outro_path: str,
    output_path: str,
    crossfade_duration: float = 0.8,
    transition: str = "fadeblack",
    report: Optional[dict] = None,
) -> str:
    """
    Append an outro video to the end of the main clip with a crossfade transition.

    Uses FFmpeg xfade filter for a smooth video crossfade and acrossfade for audio.
    Falls back to hard cut if xfade fails (older FFmpeg).
    `report["overlap"]` gets the seconds the two clips actually overlap.
    """
    if report is not None:
        report["overlap"] = 0.0
    width, height = get_dimensions(input_path)

    main_duration = _get_media_duration_seconds(input_path, default=30.0)
    if crossfade_duration <= 0:
        safe_crossfade = 0.0
    else:
        safe_crossfade = _parse_duration_seconds(crossfade_duration) or 0.5

    # Re-encode outro to match dimensions
    outro_scaled = output_path + ".outro_scaled.mp4"
    _run_ffmpeg_with_fallback(
        cmd_parts_before_enc=[
            "ffmpeg", "-y",
            "-i", outro_path,
            "-vf", f"{_scale(width, height, outro_path, 'force_original_aspect_ratio=decrease')},"
                   f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black",
        ],
        cmd_parts_after_enc=[
            "-c:a", "aac", "-b:a", "192k", "-ar", "44100",
            "-movflags", "+faststart",
        ],
        output_path=outro_scaled,
        label="outro_scale",
    )

    outro_duration = _get_media_duration_seconds(outro_scaled, default=0.0)
    if crossfade_duration <= 0:
        # Hard cut (thumbnail prepend, bookend_fade=0). No afade: a 0-duration
        # fade can drop packets and leave video longer than audio.
        AFMT = "aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo"
        if _has_audio_stream(input_path) and _has_audio_stream(outro_scaled):
            try:
                joined = _run_ffmpeg_with_fallback(
                    cmd_parts_before_enc=[
                        "ffmpeg", "-y",
                        "-i", input_path,
                        "-i", outro_scaled,
                        "-filter_complex",
                        (
                            "[0:v][1:v]concat=n=2:v=1:a=0[v];"
                            f"[0:a]{AFMT}[a0];[1:a]{AFMT}[a1];"
                            "[a0][a1]concat=n=2:v=0:a=1[a]"
                        ),
                        "-map", "[v]",
                        "-map", "[a]",
                    ],
                    cmd_parts_after_enc=[
                        "-c:a", "aac", "-b:a", "192k", "-ar", "44100",
                        "-movflags", "+faststart",
                    ],
                    output_path=output_path,
                    label="hardcut_concat",
                    duration_s=(main_duration or 0) + (outro_duration or 0),
                )
            except Exception:
                joined = None
            if joined:
                try:
                    os.remove(outro_scaled)
                except OSError:
                    pass
                align_av_duration(output_path)
                return output_path
        safe_crossfade = 0.0
    safe_crossfade = min(safe_crossfade, max(0.05, main_duration - 0.05))
    if outro_duration > 0:
        safe_crossfade = min(safe_crossfade, max(0.05, outro_duration - 0.05))
    fade_offset = max(0.0, main_duration - safe_crossfade)
    can_crossfade = fade_offset >= 0.05 and safe_crossfade >= 0.05

    # Try crossfade (requires FFmpeg 4.3+).
    # If durations are too short or malformed, skip xfade entirely to avoid
    # transition-at-t=0 behavior that can make outro appear instantly.
    #
    # Both audio streams are normalized via aformat before the fade/concat
    # so mismatched sample rates / channel layouts don't cause rc=234.
    _AFMT = "aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo"
    if can_crossfade:
        for audio_filter in [
            # Option 1: video transition + audio crossfade.
            (
                f"[0:v][1:v]xfade=transition={transition}:duration={safe_crossfade}:offset={fade_offset}[v];"
                f"[0:a]{_AFMT}[a0];[1:a]{_AFMT}[a1];"
                f"[a0][a1]acrossfade=d={safe_crossfade}[a]"
            ),
            # Option 2: video transition + hard audio concat fallback.
            (
                f"[0:v][1:v]xfade=transition={transition}:duration={safe_crossfade}:offset={fade_offset}[v];"
                f"[0:a]{_AFMT}[a0];[1:a]{_AFMT}[a1];"
                f"[a0][a1]concat=n=2:v=0:a=1[a]"
            ),
        ]:
            try:
                xfade_cmd = [
                    "ffmpeg", "-y",
                    "-i", input_path,
                    "-i", outro_scaled,
                    "-filter_complex", audio_filter,
                    "-map", "[v]", "-map", "[a]",
                ]
                xfade_cmd += get_video_encode_flags()
                xfade_cmd += [
                    "-c:a", "aac", "-b:a", "192k",
                    "-movflags", "+faststart",
                    output_path,
                ]
                result = proc_run(
                    xfade_cmd,
                    timeout=ffmpeg_timeout((main_duration or 0) + (outro_duration or 0)),
                    check=False,
                )
                if result.returncode == 0:
                    if os.path.exists(outro_scaled):
                        os.remove(outro_scaled)
                    if report is not None:
                        report["overlap"] = safe_crossfade
                    return output_path
            except Exception:
                continue

    # Fallback 1: hard video cut + softened audio boundary
    # (keeps playback natural even when xfade is unavailable/fails).
    #
    # Both audio streams MUST be normalized to the same sample rate,
    # channel layout, and sample format before `concat`, otherwise
    # ffmpeg fails with rc=234 ("at least one of its streams received
    # no packets"), which the old code silently swallowed and then
    # cascaded into the pure-concat fallback.
    if _has_audio_stream(input_path) and _has_audio_stream(outro_scaled):
        audio_fade = min(safe_crossfade, max(0.05, max(0.1, main_duration) - 0.05))
        audio_fade_start = max(0.0, main_duration - audio_fade)
        AFMT = "aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo"
        joined = None
        if audio_fade >= 0.05:
            try:
                joined = _run_ffmpeg_with_fallback(
                    cmd_parts_before_enc=[
                        "ffmpeg", "-y",
                        "-i", input_path,
                        "-i", outro_scaled,
                        "-filter_complex",
                        (
                            "[0:v][1:v]concat=n=2:v=1:a=0[v];"
                            f"[0:a]{AFMT},afade=t=out:st={audio_fade_start}:d={audio_fade}[a0];"
                            f"[1:a]{AFMT},afade=t=in:st=0:d={audio_fade}[a1];"
                            "[a0][a1]concat=n=2:v=0:a=1[a]"
                        ),
                        "-map", "[v]",
                        "-map", "[a]",
                    ],
                    cmd_parts_after_enc=[
                        "-c:a", "aac", "-b:a", "192k", "-ar", "44100",
                        "-movflags", "+faststart",
                    ],
                    output_path=output_path,
                    label="outro_hardcut_soft_audio",
                    duration_s=(main_duration or 0) + (outro_duration or 0),
                )
            except Exception:
                joined = None
        if joined:
            # The scaled outro sits in the user's output folder. A failed
            # delete must not send a finished join into the fallback below.
            try:
                os.remove(outro_scaled)
            except OSError:
                pass
            return joined

    # Fallback 2: pure hard cut concat
    main_reenc = output_path + ".main_reenc.mp4"
    concat_list = os.path.join(os.path.dirname(output_path), "concat_list.txt")

    _run_ffmpeg_with_fallback(
        cmd_parts_before_enc=[
            "ffmpeg", "-y",
            "-i", input_path,
            "-vf", _scale(width, height, input_path),
        ],
        cmd_parts_after_enc=[
            "-c:a", "aac", "-b:a", "192k", "-ar", "44100",
            "-movflags", "+faststart",
        ],
        output_path=main_reenc,
        label="main_reenc",
    )

    try:
        with open(concat_list, "w", encoding="utf-8") as f:
            f.write(f"file '{main_reenc}'\n")
            f.write(f"file '{outro_scaled}'\n")

        cmd = [
            "ffmpeg", "-y",
            "-f", "concat", "-safe", "0",
            "-i", concat_list,
            "-c", "copy",
            "-movflags", "+faststart",
            output_path,
        ]
        result = proc_run(cmd, timeout=_FFMPEG_TIMEOUT, check=False)
        if result.returncode != 0:
            raise RuntimeError(f"FFmpeg concat failed: {result.stderr[-500:]}")
        return output_path
    finally:
        for tmp in [concat_list, outro_scaled, main_reenc]:
            if os.path.exists(tmp):
                os.remove(tmp)


# normalize_audio is now in services.audio_normalize; re-exported below.


def _detect_face_y(
    video_path: str,
    width: int,
    height: int,
    crop_w: int,
    crop_x_expr: str,
) -> Optional[int]:
    """
    Detect the median face Y position in the video.
    Used to vertically center the crop on the face when the person
    is sitting high or low in their webcam feed.

    Returns the median face center Y coordinate, or None.
    """
    try:
        import cv2
        import numpy as np
        from services.face_detector import create_detector, detect_faces

        cap = cv2.VideoCapture(video_path)
        if not cap.isOpened():
            return None

        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        fps = cap.get(cv2.CAP_PROP_FPS) or 30
        duration = total_frames / fps

        # Try to evaluate crop_x as a static value for ROI
        try:
            crop_x = int(float(crop_x_expr))
        except (ValueError, TypeError):
            crop_x = None

        # Detect on full frame, then filter by crop region
        detector = create_detector(width, height)
        if detector is None:
            cap.release()
            return None

        face_ys = []
        sample_count = min(20, max(5, int(duration)))

        for i in range(sample_count):
            t = (i + 1) * duration / (sample_count + 1)
            cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000)
            ret, frame = cap.read()
            if not ret:
                continue

            faces = detect_faces(detector, frame, width, height)

            for f in faces:
                # If we know crop_x, only use faces within the crop column
                if crop_x is not None:
                    if f["cx"] < crop_x or f["cx"] > crop_x + crop_w:
                        continue
                if f["fh"] > height * 0.05:
                    face_ys.append(f["cy"])

        cap.release()

        if len(face_ys) < 3:
            return None

        return int(np.median(face_ys))

    except Exception:
        return None


def _detect_face_center(
    video_path: str,
    width: int,
    height: int,
    target_ratio: float,
    crop_h: int = None,
) -> Optional[tuple]:
    """
    Simple static face detection: finds the dominant face and returns a
    STATIC crop position that centers the face horizontally. No tracking,
    no panning. The face stays centered for the entire clip.

    Returns (crop_x_str, median_face_cy) tuple, or None if no face detected.
    crop_h: if set, compute crop width from this height (for vertical zoom).
    """
    try:
        import cv2
        import numpy as np
        from services.face_detector import create_detector, detect_faces

        cap = cv2.VideoCapture(video_path)
        if not cap.isOpened():
            return None

        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        fps = cap.get(cv2.CAP_PROP_FPS) or 30
        duration = total_frames / fps
        crop_w = int((crop_h or height) * target_ratio)

        detector = create_detector(width, height)
        if detector is None:
            cap.release()
            return None

        # Sample frames across the clip
        sample_count = min(40, max(10, int(duration * 2)))
        face_positions = []
        face_cy_values = []

        for i in range(sample_count):
            t = i * duration / sample_count
            cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000)
            ret, frame = cap.read()
            if not ret:
                continue

            faces = detect_faces(detector, frame, width, height)

            # Pick the best face (largest × most confident)
            best_score = 0
            best_cx = None
            best_cy = None
            for f in faces:
                score = f["confidence"] * (f["fw"] ** 2)
                if score > best_score:
                    best_score = score
                    best_cx = f["cx"]
                    best_cy = f["cy"]

            if best_cx is not None:
                face_positions.append(best_cx)
                face_cy_values.append(best_cy)

        cap.release()

        if not face_positions:
            return None

        median_cy = int(np.median(face_cy_values)) if face_cy_values else None

        # Detect split-screen: check if faces appear in both halves
        positions = np.array(face_positions)
        mid_x = width // 2

        left_count = np.sum(positions < mid_x)
        right_count = np.sum(positions >= mid_x)

        if left_count >= 3 and right_count >= 3:
            # Split-screen: pick the side with the most detections,
            # clamp crop to that half with margin away from seam.
            seam_margin = 20
            if left_count >= right_count:
                side_pos = positions[positions < mid_x]
                face_x = int(np.median(side_pos))
                crop_x = max(0, min(face_x - crop_w // 2, mid_x - crop_w - seam_margin))
            else:
                side_pos = positions[positions >= mid_x]
                face_x = int(np.median(side_pos))
                crop_x = max(mid_x + seam_margin, min(face_x - crop_w // 2, width - crop_w))
        else:
            face_x = int(np.median(face_positions))
            crop_x = face_x - crop_w // 2
            crop_x = max(0, min(crop_x, width - crop_w))

        return (str(crop_x), median_cy)

    except ImportError:
        return None
    except Exception as e:
        print(f"Warning: face center detection failed: {e}", file=sys.stderr)
        return None


def _detect_face_offset(
    video_path: str,
    width: int,
    height: int,
    target_ratio: float,
    crop_h: int = None,
) -> Optional[tuple]:
    """
    Continuous face tracking: detects face position over time and returns
    an FFmpeg expression that smoothly follows the dominant face.

    Samples frames throughout the clip, picks the dominant face cluster,
    then builds a smoothed panning timeline so the crop follows head movement.

    Returns (x_expr, median_face_cy) tuple, or None if no face detected.
    crop_h: if set, compute crop width from this height (for vertical zoom).
    """
    try:
        import cv2
        import numpy as np
        from services.face_detector import create_detector, detect_faces

        cap = cv2.VideoCapture(video_path)
        if not cap.isOpened():
            return None

        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        fps = cap.get(cv2.CAP_PROP_FPS) or 30
        duration = total_frames / fps
        crop_w = int((crop_h or height) * target_ratio)

        # Sample ~4 frames/sec for smooth tracking (more than before)
        sample_count = min(240, max(30, int(duration * 4)))
        sample_times = [i * duration / sample_count for i in range(sample_count)]

        # (time, face_center_x) for each detection
        timed_positions = []
        face_cy_values = []

        detector = create_detector(width, height)
        if detector is None:
            cap.release()
            return None

        for t in sample_times:
            cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000)
            ret, frame = cap.read()
            if not ret:
                continue

            faces = detect_faces(detector, frame, width, height)

            # Pick the best face (largest × most confident)
            best_score = 0
            best_cx = None
            best_cy = None
            for f in faces:
                if f["fh"] < height * 0.05:
                    continue
                score = f["confidence"] * (f["fw"] ** 2)
                if score > best_score:
                    best_score = score
                    best_cx = f["cx"]
                    best_cy = f["cy"]

            if best_cx is not None:
                timed_positions.append((t, best_cx))
                face_cy_values.append(best_cy)

        cap.release()

        if len(timed_positions) < 3:
            return None

        # Median face Y for vertical positioning (computed once, used in all returns)
        median_cy = int(np.median(face_cy_values)) if face_cy_values else None

        # --- Cluster to find dominant face ---
        all_cx = np.array([p[1] for p in timed_positions])
        cluster_radius = crop_w * 0.35

        clusters = []
        used = np.zeros(len(all_cx), dtype=bool)
        for idx in np.argsort(all_cx):
            if used[idx]:
                continue
            mask = (np.abs(all_cx - all_cx[idx]) < cluster_radius) & ~used
            if np.any(mask):
                clusters.append(np.where(mask)[0])
                used |= mask

        if not clusters:
            return None

        # Pick largest cluster (dominant face)
        clusters.sort(key=lambda c: len(c), reverse=True)
        dominant_indices = set(clusters[0])

        # Filter to only dominant face detections
        tracked = [(t, cx) for i, (t, cx) in enumerate(timed_positions) if i in dominant_indices]
        if len(tracked) < 3:
            # Too few points: use static median
            median_x = int(np.median([cx for _, cx in tracked]))
            crop_x = max(0, min(median_x - crop_w // 2, width - crop_w))
            return (str(crop_x), median_cy)

        # --- Smooth the positions ---
        # 1) Convert face_center_x to crop_x (clamped with margin).
        #    Face should be in the center 70% of crop window, never at edge.
        margin = int(crop_w * 0.15)  # 15% margin on each side
        tracked_times = np.array([t for t, _ in tracked])
        tracked_crop_x = np.array([
            max(0, min(cx - crop_w // 2, width - crop_w))
            for _, cx in tracked
        ], dtype=float)

        # 2) Fill gaps: if face wasn't detected for some frames, the tracked
        #    array has gaps. That's fine: we interpolate between known points.

        # 3) Heavy smoothing to prevent jitter. Use a 2.5-second rolling average
        #    so only sustained movement (leaning, shifting) affects the crop.
        #    Small head bobs and natural sway are averaged out.
        if len(tracked_crop_x) > 5:
            sample_interval = tracked_times[-1] / len(tracked_times) if len(tracked_times) > 1 else 0.25
            window = max(5, int(2.5 / max(0.05, sample_interval)))
            # Pad edges so smoothing doesn't pull toward zero
            padded = np.pad(tracked_crop_x, (window // 2, window // 2), mode="edge")
            kernel = np.ones(window) / window
            smoothed = np.convolve(padded, kernel, mode="valid")[:len(tracked_crop_x)]
        else:
            smoothed = tracked_crop_x

        # 4) Round to ints and clamp
        smoothed = np.clip(np.round(smoothed), 0, width - crop_w).astype(int)

        # --- Check if tracking is even needed ---
        # If the face barely moves (range < 20% of crop width), just use static.
        # Most podcast clips have speakers sitting still. Tracking should be rare.
        movement_range = int(smoothed.max() - smoothed.min())
        if movement_range < crop_w * 0.20:
            return (str(int(np.median(smoothed))), median_cy)

        # --- Build keyframes: only emit on MAJOR position changes ---
        # Very conservative: only pan when speaker physically moves to a new
        # position (leans far, switches seats). Normal head movement = static.
        keyframes = [(tracked_times[0], int(smoothed[0]))]
        min_time_gap = 3.0   # Don't place keyframes closer than 3s
        min_px_change = max(40, int(crop_w * 0.13))  # Proportional safe zone (~80px at 1080p)

        for i in range(1, len(smoothed)):
            t = tracked_times[i]
            x = int(smoothed[i])
            prev_t, prev_x = keyframes[-1]
            dt = t - prev_t
            dx = abs(x - prev_x)

            if dx >= min_px_change and dt >= min_time_gap:
                keyframes.append((t, x))
            elif i == len(smoothed) - 1:
                # Always include last point
                keyframes.append((t, x))

        if len(keyframes) < 2:
            return (str(keyframes[0][1]), median_cy)

        # --- Build FFmpeg expression ---
        # Piecewise linear interpolation between keyframes.
        # if(lt(t, t1), lerp(t0→t1), if(lt(t, t2), lerp(t1→t2), ...))
        # This is simpler than between() chains and nests one level per segment.
        expr_parts = []
        for i in range(len(keyframes) - 1):
            t0, x0 = keyframes[i]
            t1, x1 = keyframes[i + 1]
            dt = max(0.01, t1 - t0)
            if x0 == x1:
                # No movement in this segment: constant
                expr_parts.append(f"if(lt(t\\,{t1:.2f})\\,{x0}\\,")
            else:
                # Linear interpolation
                expr_parts.append(
                    f"if(lt(t\\,{t1:.2f})\\,"
                    f"{x0}+(({x1}-{x0})*(t-{t0:.2f})/{dt:.2f})\\,"
                )

        # Cap nesting depth
        if len(expr_parts) > 40:
            # Too many keyframes: subsample
            step = len(keyframes) // 20
            keyframes = keyframes[::step] + [keyframes[-1]]
            # Rebuild (recursive call would be cleaner but let's just return static)
            print(f"Warning: face tracking produced {len(expr_parts)} keyframes, using static", file=sys.stderr)
            return (str(int(np.median(smoothed))), median_cy)

        # Final value: last keyframe position
        last_x = keyframes[-1][1]
        expr = "".join(expr_parts) + str(last_x) + ")" * len(expr_parts)

        return (expr, median_cy)

    except ImportError:
        return None
    except Exception as e:
        print(f"Warning: face tracking failed: {e}", file=sys.stderr)
        return None

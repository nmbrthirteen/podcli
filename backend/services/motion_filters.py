"""Pure helpers for building ffmpeg motion-aware filter expressions.

All functions here are side-effect-free: they take keyframe / window
lists and return strings or lists. No ffmpeg is actually invoked from
this module: the caller passes the returned expressions into a
filter_complex graph.

Extracted from video_processor.py so the pure math can be unit-tested
in isolation.
"""

from __future__ import annotations


def build_cam_expr(
    keyframes: list,
    duration: float,
    is_split: bool,
    max_parts: int = 80,
) -> str | None:
    """Build an FFmpeg crop_x expression from SmoothedCameraman keyframes.

    keyframes: [(time, crop_x), ...]
    Returns the expression string, or None if too complex to express.
    """
    if not keyframes:
        return None
    # Ensure t=0 covered.
    if keyframes[0][0] > 0.05:
        keyframes = [(0, keyframes[0][1])] + keyframes
    if len(keyframes) == 1:
        return str(keyframes[0][1])

    def _eased_move_expr(start_t: float, move_t: float, start_x: int, end_x: int) -> str:
        # Smootherstep (6t^5 − 15t^4 + 10t^3) gives a softer start/landing
        # than smoothstep while still finishing inside the bounded window.
        progress = f"((t-{start_t:.3f})/{move_t:.3f})"
        eased = (
            f"((6*({progress})*({progress})*({progress})*({progress})*({progress}))"
            f"-(15*({progress})*({progress})*({progress})*({progress}))"
            f"+(10*({progress})*({progress})*({progress})))"
        )
        return f"{start_x}+(({end_x}-{start_x})*{eased})"

    parts: list[str] = []
    for i in range(len(keyframes) - 1):
        t0, x0 = keyframes[i]
        t1, x1 = keyframes[i + 1]
        dt = max(0.01, t1 - t0)
        kind, move_t = _cam_move(x0, x1, dt, is_split)

        if kind == "hold":
            parts.append(f"if(between(t\\,{t0:.3f}\\,{t1:.3f})\\,{x0}\\,")
        elif kind == "cut":
            parts.append(f"if(between(t\\,{t0:.3f}\\,{t1:.3f})\\,{x1}\\,")
        elif kind == "quick":
            pan_end_t = round(t0 + move_t, 3)
            parts.append(
                f"if(between(t\\,{t0:.3f}\\,{pan_end_t:.3f})\\,"
                f"{_eased_move_expr(t0, move_t, x0, x1)}\\,"
            )
            if pan_end_t < t1:
                parts.append(f"if(between(t\\,{pan_end_t:.3f}\\,{t1:.3f})\\,{x1}\\,")
        else:
            parts.append(
                f"if(between(t\\,{t0:.3f}\\,{t1:.3f})\\,"
                f"{_eased_move_expr(t0, dt, x0, x1)}\\,"
            )

    if len(parts) > max_parts:
        return None

    return "".join(parts) + str(keyframes[-1][1]) + ")" * len(parts)


def _cam_move(x0: int, x1: int, dt: float, is_split: bool) -> tuple[str, float]:
    """How build_cam_expr gets from x0 to x1, and how long the move takes.

    hold: negligible movement, x0 holds. cut: the new framing shows from the
    first keyframe on. quick: a short bounded reframe. ease: an eased pan
    across the whole gap, read like a camera operator.
    """
    jump = abs(x1 - x0)
    # A split/single layout change is already a source edit. Moving the
    # crop for even a few frames after that edit creates a second, very
    # noticeable jump (usually a flash of wall or the split seam), so it
    # holds the new framing from the source cut onward. Very large jumps in
    # non-split layouts also read better as cuts than as long slides.
    if jump < 2:
        return "hold", 0.0
    if jump >= (24 if is_split else 180):
        return "cut", 0.0
    if jump >= 90:
        return "quick", min(0.08 if is_split else 0.18, dt)
    return "ease", dt


def cam_expr_cut_times(
    keyframes: list,
    min_jump: float,
    is_split: bool,
    within: float = 0.5,
) -> list[float]:
    """Times the build_cam_expr expression lands on a new framing.

    Only a move of min_jump or more counts. A cut shows at its first
    keyframe, a pan where it lands, and a pan longer than `within` seconds
    is the camera following a face.
    """
    times = []
    for (t0, x0), (t1, x1) in zip(keyframes, keyframes[1:]):
        if abs(x1 - x0) < min_jump:
            continue
        kind, move_t = _cam_move(x0, x1, max(0.01, t1 - t0), is_split)
        if kind == "cut":
            times.append(round(float(t0), 3))
        elif kind != "hold" and move_t <= within:
            times.append(round(float(t0) + move_t, 3))
    return times


def motion_windows_from_keyframes(
    keyframes: list,
    min_jump: int = 60,
    max_window_duration: float = 0.5,
    max_windows: int = 16,
) -> list[tuple[float, float]]:
    """Find short reframe windows worth accenting with blur / zoom."""
    windows: list[tuple[float, float]] = []
    for i in range(len(keyframes) - 1):
        t0, x0 = keyframes[i]
        t1, x1 = keyframes[i + 1]
        if abs(x1 - x0) < min_jump:
            continue
        dt = t1 - t0
        if dt <= 0.01 or dt > max_window_duration:
            continue
        windows.append((t0, t1))

    if not windows or len(windows) > max_windows:
        return []
    return windows


def expand_motion_windows(
    windows: list[tuple[float, float]],
    pad_before: float = 0.03,
    pad_after: float = 0.05,
) -> list[tuple[float, float]]:
    """Pad and merge adjacent motion windows so blur eases in and out."""
    if not windows:
        return []

    expanded: list[tuple[float, float]] = []
    for t0, t1 in windows:
        start = max(0.0, t0 - pad_before)
        end = t1 + pad_after
        if expanded and start <= expanded[-1][1] + 0.01:
            expanded[-1] = (expanded[-1][0], max(expanded[-1][1], end))
        else:
            expanded.append((start, end))
    return expanded


def build_motion_blur_filter(
    keyframes: list,
    min_jump: int = 60,
    max_window_duration: float = 0.5,
    max_windows: int = 16,
    core_sigma: float = 3.8,
    core_steps: int = 2,
    core_pad_before: float = 0.02,
    core_pad_after: float = 0.05,
    outer_sigma: float = 1.6,
    outer_steps: int = 1,
    outer_pad_before: float = 0.05,
    outer_pad_after: float = 0.08,
) -> str:
    """Build a layered full-frame blur filter for motion windows.

    A soft outer blur eases the transition in and out, while a tighter
    core blur covers the actual crop move. Empty string when no windows
    qualify (caller concatenates safely).
    """
    base_windows = motion_windows_from_keyframes(
        keyframes=keyframes,
        min_jump=min_jump,
        max_window_duration=max_window_duration,
        max_windows=max_windows,
    )
    if not base_windows:
        return ""

    outer_windows = expand_motion_windows(
        base_windows,
        pad_before=outer_pad_before,
        pad_after=outer_pad_after,
    )
    core_windows = expand_motion_windows(
        base_windows,
        pad_before=core_pad_before,
        pad_after=core_pad_after,
    )

    outer_enable = "+".join(
        f"between(t\\,{t0:.3f}\\,{t1:.3f})" for t0, t1 in outer_windows
    )
    core_enable = "+".join(
        f"between(t\\,{t0:.3f}\\,{t1:.3f})" for t0, t1 in core_windows
    )
    return (
        f",gblur=sigma={outer_sigma:.1f}:steps={outer_steps}:enable='{outer_enable}'"
        f",gblur=sigma={core_sigma:.1f}:steps={core_steps}:enable='{core_enable}'"
    )


def build_motion_zoom_filter(
    keyframes: list,
    target_w: int,
    target_h: int,
    min_jump: int = 60,
    max_window_duration: float = 0.5,
    max_windows: int = 16,
    max_zoom: float = 0.018,
) -> str:
    """Build a tiny center-zoom bump filter for motion windows.

    The goal is a subliminal push that reads as an editorial beat, not
    a visible punch-in. Empty string when no windows qualify.
    """
    windows = motion_windows_from_keyframes(
        keyframes=keyframes,
        min_jump=min_jump,
        max_window_duration=max_window_duration,
        max_windows=max_windows,
    )
    if not windows:
        return ""

    bumps: list[str] = []
    for t0, t1 in windows:
        dt = max(0.01, t1 - t0)
        progress = f"((t-{t0:.3f})/{dt:.3f})"
        bumps.append(
            f"(16*pow({progress}\\,2)*pow((1-{progress})\\,2)*between(t\\,{t0:.3f}\\,{t1:.3f}))"
        )

    zoom_expr = "+".join(bumps)
    return (
        f",scale=w='iw*(1+{max_zoom:.4f}*({zoom_expr}))'"
        f":h='ih*(1+{max_zoom:.4f}*({zoom_expr}))'"
        f":eval=frame,crop={target_w}:{target_h}:(iw-{target_w})/2:(ih-{target_h})/2"
    )


def simplify_keyframes(keyframes: list, tolerance: int = 5) -> list:
    """Remove intermediate keyframes that lie on a line between neighbours."""
    if len(keyframes) <= 2:
        return keyframes
    result = [keyframes[0]]
    for i in range(1, len(keyframes) - 1):
        t_prev, x_prev = result[-1]
        t_curr, x_curr = keyframes[i]
        t_next, x_next = keyframes[i + 1]
        dt_total = t_next - t_prev
        if dt_total < 0.01:
            continue
        expected = x_prev + (x_next - x_prev) * (t_curr - t_prev) / dt_total
        if abs(x_curr - expected) > tolerance:
            result.append(keyframes[i])
    result.append(keyframes[-1])
    return result


def build_offset_expr(keyframes: list, time_shift: float = 0.0) -> str | None:
    """A piecewise ffmpeg expression for an offset path: holds, joined by eased ramps.

    keyframes: [(time, offset_px), ...] from look_room_keyframes. time_shift
    moves the path earlier, for a part rendered from a seek into the clip.
    """
    if not keyframes:
        return None
    keys = [(t - time_shift, x) for t, x in keyframes]
    parts = []
    # Each part only says where it ends: everything before it was taken by
    # the parts ahead of it in the chain.
    for (t0, x0), (t1, x1) in zip(keys, keys[1:]):
        if x0 == x1 or t1 - t0 < 0.01:
            parts.append(f"if(lt(t\\,{t1:.3f})\\,{x0}\\,")
            continue
        p = f"((t-{t0:.3f})/{t1 - t0:.3f})"
        eased = f"(3*{p}*{p}-2*{p}*{p}*{p})"
        parts.append(f"if(lt(t\\,{t1:.3f})\\,{x0}+({x1 - x0})*{eased}\\,")
    return "".join(parts) + str(keys[-1][1]) + ")" * len(parts)


def with_offset(base_x_expr: str, offset_expr: str | None, max_x: int) -> str:
    """Add an offset path to a crop x, clamped so the window stays on the frame."""
    if not offset_expr:
        return base_x_expr
    return f"clip(({base_x_expr})+({offset_expr})\\,0\\,{max_x})"
